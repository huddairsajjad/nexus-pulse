"""
Comprehensive Verification Suite for Audited Fixes & Multi-Tenant Operator Isolation:
1. Mailbox password masking in HTTP responses + blank/redacted password preservation on PUT.
2. Mailbox connectivity test endpoint (/api/mailboxes/{id}/test) & strict owner isolation.
3. lead_id-scoped recipient override (no cross-lead overwrite when sharing overridden email).
4. Transient SMTP failure/timeout retains APPROVED (no BOUNCED misclassification or bounce rate inflation),
   and mark_lead_dispatched clears stale bounced_at / bounce_reason.
5. send-hot-reply & update_outreach_lead_status scope strictly to target lead_id/queue_id,
   append outbound turn to thread_history, and report WEBHOOK vs SMTP accurately.
6. Multi-turn reply history preservation, quote artifact cleanup, and CLOSED persistence on NEUTRAL ack.
7. Scraper SEO generic title rejection & UK/US/USA/UAE template grammar + live_mongo SQLite split-brain elimination.
8. Full Admin vs Operator A vs Operator B strict data isolation across kanban, pending, hot leads,
   mailboxes, templates, deliverability, and suppressed entities.
"""

import os
import sys
import uuid
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("NEXUS_TEST_MODE", "1")

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from api.app import create_app
from auth.jwt_handler import create_access_token
from core.agents.scraper_agent import DeepScraperAgent
from core.outreach.approval_gate import get_approval_gate
from core.outreach.inbox_rotator import get_inbox_rotator
from core.outreach.reply_listener import ReplyClassifier, get_reply_listener
from core.outreach.template_manager import get_template_manager
from database.db_engine import get_db_engine
from database.mongo_engine import get_mongo_engine


class TestAuditFixesAndIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.client = TestClient(cls.app)
        cls.db = get_db_engine()
        cls.mongo = get_mongo_engine()
        cls.gate = get_approval_gate()
        cls.rotator = get_inbox_rotator()
        cls.listener = get_reply_listener()
        cls.tpl_mgr = get_template_manager()

    def setUp(self):
        self.tag = uuid.uuid4().hex[:6]
        self.op_a_id = f"op_a_{self.tag}"
        self.op_a_user = f"op_alpha_{self.tag}"
        self.op_a_token = create_access_token(self.op_a_id, self.op_a_user, "operator", "Operator Alpha")
        self.headers_a = {"Authorization": f"Bearer {self.op_a_token}"}

        self.op_b_id = f"op_b_{self.tag}"
        self.op_b_user = f"op_beta_{self.tag}"
        self.op_b_token = create_access_token(self.op_b_id, self.op_b_user, "operator", "Operator Beta")
        self.headers_b = {"Authorization": f"Bearer {self.op_b_token}"}

        self.admin_id = f"adm_{self.tag}"
        self.admin_user = f"admin_audit_{self.tag}"
        self.admin_token = create_access_token(self.admin_id, self.admin_user, "admin", "Huddair Sajjad")
        self.headers_admin = {"Authorization": f"Bearer {self.admin_token}"}

    def tearDown(self):
        with self.db.get_connection() as conn:
            for tbl in ("outreach_queue", "inbox_replies", "mailbox_rotator", "service_templates", "suppressed_entities"):
                conn.execute(f"DELETE FROM {tbl} WHERE operator_id LIKE 'op_%' OR operator_id LIKE 'adm_%' OR owner_username LIKE 'op_%' OR owner_username LIKE 'admin_audit_%'")
            conn.execute("DELETE FROM followup_sequences WHERE lead_id LIKE 'lcc.%' OR lead_id LIKE 'craftex.%' OR recipient_email LIKE '%@example.com' OR recipient_email LIKE '%@gmail.com'")
            conn.execute("DELETE FROM vault_leads WHERE operator_id LIKE 'op_%' OR operator_id LIKE 'adm_%' OR owner_username LIKE 'op_%' OR owner_username LIKE 'admin_audit_%'")
            conn.commit()
        if self.mongo and self.mongo.db is not None:
            for coll in ("outreach", "leads", "inbox_replies", "mailboxes", "service_templates", "logs"):
                self.mongo.db[coll].delete_many({"operator_id": {"$regex": "^(op_|adm_)"}})

    def _seed_two_leads_same_override(self, op_id: str, owner_u: str, shared_email: str):
        now = "2026-12-01T12:00:00+00:00"
        q1 = f"q1_{self.tag}"
        q2 = f"q2_{self.tag}"
        l1 = f"lcc.co.uk_info@lcc.co.uk_{self.tag}"
        l2 = f"craftex.co.uk_info@craftex.co.uk_{self.tag}"
        with self.db.get_connection() as conn:
            for qid, lid, comp, rec in [
                (q1, l1, "London Construction Contractor Ltd", "info@lcc.co.uk"),
                (q2, l2, "Craftex", "info@craftex.co.uk"),
            ]:
                conn.execute("""
                    INSERT INTO outreach_queue (
                        id, lead_id, channel, recipient, company_name, subject, message_body,
                        status, target_country, operator_id, owner_username, tenant_id, created_at
                    ) VALUES (?, ?, 'EMAIL', ?, ?, ?, ?, 'PENDING_APPROVAL', 'UK', ?, ?, ?, ?)
                """, (qid, lid, rec, comp, f"Commercial Inquiry - {comp}", f"Body for {comp}", op_id, owner_u, op_id, now))
            conn.commit()
        if self.mongo and self.mongo.db is not None:
            for qid, lid, comp, rec in [
                (q1, l1, "London Construction Contractor Ltd", "info@lcc.co.uk"),
                (q2, l2, "Craftex", "info@craftex.co.uk"),
            ]:
                self.mongo.db.leads.insert_one({
                    "id": lid, "lead_id": lid, "company_name": comp,
                    "primary_email": rec, "status": "queued",
                    "operator_id": op_id, "owner_username": owner_u, "tenant_id": op_id,
                    "created_at": now,
                })
                self.mongo.db.outreach.insert_one({
                    "id": qid, "queue_id": qid, "lead_id": lid, "company_name": comp,
                    "recipient": rec, "subject": f"Commercial Inquiry - {comp}",
                    "message_body": f"Body for {comp}", "status": "PENDING_APPROVAL",
                    "operator_id": op_id, "owner_username": owner_u, "tenant_id": op_id,
                    "created_at": now,
                })
        return q1, q2, l1, l2

    def test_01_mailbox_password_masking_and_redacted_preserve_for_operator_and_admin(self):
        for hdrs, label in [(self.headers_a, "op"), (self.headers_admin, "adm")]:
            email_addr = f"{label}-{self.tag}@gmail.com"
            res = self.client.post("/api/mailboxes", headers=hdrs, json={
                "email_address": email_addr,
                "display_name": f"{label} Sender",
                "daily_limit": 45,
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 587,
                "smtp_password": "secret-app-password",
                "webhook_url": "https://script.google.com/macros/s/test/exec",
            })
            self.assertEqual(res.status_code, 200, res.text)
            mb_id = res.json()["id"]

            listed = self.client.get("/api/outreach/mailboxes", headers=hdrs).json()
            mine = [m for m in listed if m["id"] == mb_id]
            self.assertEqual(len(mine), 1)
            self.assertEqual(mine[0]["smtp_password"], "", "HTTP response must mask smtp_password")
            self.assertEqual(mine[0]["imap_password"], "", "HTTP response must mask imap_password")
            self.assertTrue(mine[0]["has_smtp_password"])

            # Updating webhook with blank / [REDACTED] password must preserve original secret in DB
            upd = self.client.put(f"/api/mailboxes/{mb_id}", headers=hdrs, json={
                "smtp_password": "[REDACTED]",
                "daily_limit": 40,
            })
            self.assertEqual(upd.status_code, 200, upd.text)
            stored = self.mongo.db.mailboxes.find_one({"id": mb_id})
            self.assertEqual(stored["smtp_password"], "secret-app-password")
            self.assertEqual(stored["imap_password"], "secret-app-password")

    def test_02_recipient_override_does_not_overwrite_other_lead_sharing_email(self):
        shared_email = f"shared_{self.tag}@gmail.com"
        q1, q2, l1, l2 = self._seed_two_leads_same_override(self.op_a_id, self.op_a_user, shared_email)

        r1 = self.client.post("/api/outreach/approve", headers=self.headers_a, json={
            "queue_id": q1,
            "edited_recipient": shared_email,
            "edited_subject": "Commercial Inquiry - London Construction Contractor Ltd",
            "edited_body": "Body 1",
            "edited_company_name": "London Construction Contractor Ltd",
        })
        self.assertEqual(r1.status_code, 200, r1.text)

        r2 = self.client.post("/api/outreach/approve", headers=self.headers_a, json={
            "queue_id": q2,
            "edited_recipient": shared_email,
            "edited_subject": "Commercial Inquiry - Craftex",
            "edited_body": "Body 2",
            "edited_company_name": "Craftex",
        })
        self.assertEqual(r2.status_code, 200, r2.text)

        lead1_doc = self.mongo.db.leads.find_one({"lead_id": l1})
        lead2_doc = self.mongo.db.leads.find_one({"lead_id": l2})
        self.assertEqual(lead1_doc["company_name"], "London Construction Contractor Ltd")
        self.assertEqual(lead1_doc["subject"], "Commercial Inquiry - London Construction Contractor Ltd")
        self.assertEqual(lead2_doc["company_name"], "Craftex")
        self.assertEqual(lead2_doc["recipient_email"], shared_email)

    def test_03_smtp_timeout_not_bounced_and_dispatch_clears_bounced_at(self):
        q1, _, l1, _ = self._seed_two_leads_same_override(self.op_a_id, self.op_a_user, f"t_{self.tag}@gmail.com")
        mb = self.client.post("/api/mailboxes", headers=self.headers_a, json={
            "email_address": f"smtpfail-{self.tag}@gmail.com",
            "display_name": "Alpha",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_password": "pwd",
        }).json()

        with patch("smtplib.SMTP", side_effect=TimeoutError("timed out")):
            res = self.gate.dispatch_approved_outreach(
                q1, operator_id=self.op_a_id, owner_username=self.op_a_user, bypass_window=True, tenant_id=self.op_a_id
            )
            self.assertFalse(res["success"])

        out_doc = self.mongo.db.outreach.find_one({"id": q1})
        self.assertEqual(out_doc["status"], "APPROVED", "Transient timeout must stay in APPROVED/Authorized, not BOUNCED")
        self.assertIsNone(out_doc.get("bounced_at"))

        # Simulate stale bounced_at then confirmed webhook dispatch -> must clear bounced_at
        self.mongo.db.outreach.update_one({"id": q1}, {"$set": {"bounced_at": "2026-12-01T11:00:00+00:00"}})
        self.mongo.mark_lead_dispatched(
            queue_id=q1, lead_id=l1, recipient_email=f"t_{self.tag}@gmail.com",
            mailbox_used=mb["email_address"], owner_username=self.op_a_user,
            operator_id=self.op_a_id, delivery_method="WEBHOOK", tenant_id=self.op_a_id,
        )
        out_after = self.mongo.db.outreach.find_one({"id": q1})
        self.assertEqual(out_after["status"], "SENT")
        self.assertIsNone(out_after.get("bounced_at"))
        self.assertIsNone(out_after.get("bounce_reason"))

    def test_04_hot_reply_conversion_and_multiturn_history_scoped_to_single_lead(self):
        shared_email = f"prospect_{self.tag}@gmail.com"
        q1, q2, l1, l2 = self._seed_two_leads_same_override(self.op_a_id, self.op_a_user, shared_email)
        self.client.post("/api/mailboxes", headers=self.headers_a, json={
            "email_address": f"sender_{self.tag}@gmail.com",
            "display_name": "Operator Alpha",
            "smtp_password": "pwd",
            "webhook_url": "https://script.google.com/macros/s/wh/exec",
        })
        for qid, lid, comp in [(q1, l1, "London Construction Contractor Ltd"), (q2, l2, "Craftex")]:
            self.gate.approve_outreach_item(qid, edited_recipient=shared_email, operator_id=self.op_a_id, owner_username=self.op_a_user, tenant_id=self.op_a_id)
            self.mongo.mark_lead_dispatched(qid, lid, shared_email, f"sender_{self.tag}@gmail.com", self.op_a_user, self.op_a_id, "WEBHOOK", tenant_id=self.op_a_id)
            with self.db.get_connection() as conn:
                conn.execute("UPDATE outreach_queue SET status = 'SENT', recipient = ? WHERE id = ?", (shared_email, qid))
                conn.commit()

        # Reply #1 arrives on both threads (note stray quote cleanup!)
        rep1 = self.listener.process_incoming_reply(
            sender_email=shared_email,
            subject="Re: Commercial Inquiry - London Construction Contractor Ltd",
            body='Yes, please share details"',
            lead_id=l1,
            company_name="London Construction Contractor Ltd",
            operator_id=self.op_a_id,
            owner_username=self.op_a_user,
            message_id=f"<msg1_{self.tag}@mail.gmail.com>",
            tenant_id=self.op_a_id,
        )
        rep2 = self.listener.process_incoming_reply(
            sender_email=shared_email,
            subject="Re: Commercial Inquiry - Craftex",
            body="yes i am interested",
            lead_id=l2,
            company_name="Craftex",
            operator_id=self.op_a_id,
            owner_username=self.op_a_user,
            message_id=f"<msg2_{self.tag}@mail.gmail.com>",
            tenant_id=self.op_a_id,
        )
        self.assertEqual(rep1["reply_snippet"], "Yes, please share details")

        # Send 1-Click AI Response ONLY for Lead 1 via mocked webhook
        with patch("core.outreach.approval_gate._send_webhook_request", return_value={"status": "success"}):
            send_res = self.client.post("/api/outreach/send-hot-reply", headers=self.headers_a, json={
                "reply_id": rep1["reply_id"],
                "recipient": shared_email,
                "response_body": "Here is our capability statement.",
            })
        self.assertEqual(send_res.status_code, 200, send_res.text)
        self.assertEqual(send_res.json()["dispatched_via"], "WEBHOOK")

        # Lead 1 must be CLOSED/RESOLVED/converted while Lead 2 stays HOT_LEAD!
        o1 = self.mongo.db.outreach.find_one({"id": q1})
        o2 = self.mongo.db.outreach.find_one({"id": q2})
        self.assertEqual(o1["status"], "CLOSED")
        self.assertEqual(o2["status"], "HOT_LEAD", "Lead 2 sharing the email must NOT be closed when Lead 1 converts!")
        r1_doc = self.mongo.db.inbox_replies.find_one({"lead_id": l1})
        self.assertEqual(r1_doc["status"], "RESOLVED")
        self.assertEqual(len(r1_doc["thread_history"]), 2)

        # Round 2 neutral ack on Lead 1 keeps CLOSED and preserves all 3 turns in thread_history
        self.listener.process_incoming_reply(
            sender_email=shared_email,
            subject="Re: Commercial Inquiry - London Construction Contractor Ltd",
            body='"Thank you, will do."',
            lead_id=l1,
            company_name="London Construction Contractor Ltd",
            operator_id=self.op_a_id,
            owner_username=self.op_a_user,
            message_id=f"<msg3_{self.tag}@mail.gmail.com>",
            tenant_id=self.op_a_id,
        )
        r1_after = self.mongo.db.inbox_replies.find_one({"lead_id": l1})
        o1_after = self.mongo.db.outreach.find_one({"id": q1})
        self.assertEqual(o1_after["status"], "CLOSED")
        self.assertEqual(r1_after["status"], "RESOLVED")
        self.assertEqual(len(r1_after["thread_history"]), 3)
        self.assertEqual(r1_after["cleaned_body"], "Thank you, will do.")

    def test_05_scraper_company_name_and_template_uk_grammar(self):
        cleaned = DeepScraperAgent.extract_clean_company_name(
            None, "Commercial Construction Companies in London | Craftex", "craftex.co.uk"
        )
        self.assertEqual(cleaned, "Craftex")
        cleaned_fallback = DeepScraperAgent.extract_clean_company_name(
            None, "Commercial Construction Companies in London", "craftex.co.uk"
        )
        self.assertEqual(cleaned_fallback, "Craftex")

        rendered = self.tpl_mgr.match_and_render_template(
            operator_id=self.op_a_id,
            niche="Commercial Construction",
            company_name="Craftex",
            recipient_email="info@craftex.co.uk",
            country="UK",
        )
        self.assertIn("in the UK", rendered["body"])
        self.assertNotIn("http://", rendered["body"])
        self.assertNotIn("https://", rendered["body"])

    def test_06_strict_operator_to_operator_and_admin_isolation_and_live_mongo_mode(self):
        # Seed Operator A & Admin records
        q_a, _, l_a, _ = self._seed_two_leads_same_override(self.op_a_id, self.op_a_user, f"iso_a_{self.tag}@example.com")
        mb_a = self.client.post("/api/mailboxes", headers=self.headers_a, json={
            "email_address": f"mb-a-{self.tag}@gmail.com", "display_name": "Op A", "smtp_password": "p1"
        }).json()
        tpl_a = self.client.post("/api/templates", headers=self.headers_a, json={
            "title": f"OpA Template {self.tag}", "niche": "Commercial Construction",
            "subject_template": "Sub {{company_name}}", "body_template": "Body {{company_name}}", "is_default": True
        }).json()

        # Operator B must see ZERO of Operator A's data across every endpoint
        self.assertEqual(self.client.get("/api/outreach/pending", headers=self.headers_b).json(), [])
        self.assertEqual(self.client.get("/api/kanban/leads", headers=self.headers_b).json(), [])
        self.assertEqual(self.client.get("/api/outreach/mailboxes", headers=self.headers_b).json(), [])
        self.assertEqual(self.client.get("/api/templates", headers=self.headers_b).json(), [])
        self.assertEqual(self.client.get("/api/outreach/hot-leads", headers=self.headers_b).json(), [])
        self.assertEqual(self.client.get("/api/suppressed", headers=self.headers_b).json(), [])
        self.assertEqual(self.client.get("/api/analytics/deliverability", headers=self.headers_b).json()["total_sent"], 0)

        # Operator B gets 403 testing/modifying Operator A's mailbox & template
        self.assertEqual(self.client.post(f"/api/mailboxes/{mb_a['id']}/test", headers=self.headers_b).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/templates/{tpl_a['id']}", headers=self.headers_b).status_code, 403)

        # Admin personal workspace must NOT see Operator A's records without ?operator_id=
        self.assertEqual(self.client.get("/api/outreach/pending", headers=self.headers_admin).json(), [])
        self.assertEqual(self.client.get("/api/outreach/mailboxes", headers=self.headers_admin).json(), [])
        self.assertEqual(self.client.get("/api/templates", headers=self.headers_admin).json(), [])

        # Live MongoDB mode must NOT read SQLite ghost records after MongoDB wipe
        with patch.object(self.mongo, "is_live_mongo", return_value=True):
            self.mongo.db.outreach.delete_many({"operator_id": self.op_a_id})
            self.mongo.db.inbox_replies.delete_many({"operator_id": self.op_a_id})
            # Even though SQLite still has rows from _seed_two_leads_same_override, API must return [] / 0
            self.assertEqual(self.client.get("/api/kanban/leads", headers=self.headers_a).json(), [])
            self.assertEqual(self.client.get("/api/outreach/pending", headers=self.headers_a).json(), [])
            self.assertEqual(self.client.get("/api/outreach/hot-leads", headers=self.headers_a).json(), [])
            self.assertEqual(self.client.get("/api/analytics/deliverability", headers=self.headers_a).json()["total_sent"], 0)

    def test_07_multi_operator_reply_sync_and_mailbox_isolation(self):
        from core.outreach.reply_listener import ReplyClassifier, IMAPReplyListener

        # 1. Multiple operators (A, B, C) can enroll the same relay mailbox without colliding
        shared_mb = f"shared-relay-{self.tag}@gmail.com"
        mb_a = self.rotator.enroll_mailbox(
            email_address=shared_mb, display_name="Op A", operator_id=self.op_a_id,
            owner_username=self.op_a_user, tenant_id=self.op_a_id, smtp_password="p1",
        )
        mb_b = self.rotator.enroll_mailbox(
            email_address=shared_mb, display_name="Op B", operator_id=self.op_b_id,
            owner_username=self.op_b_user, tenant_id=self.op_b_id, smtp_password="p2",
        )
        self.assertNotEqual(mb_a["id"], mb_b["id"])

        # 2. Seed Op A's Enterprise Rent lead and Op B's SKS Group lead to the SAME test recipient email
        shared_recipient = f"prospect-{self.tag}@gmail.com"
        q_a, _, l_a, _ = self._seed_two_leads_same_override(self.op_a_id, self.op_a_user, shared_recipient)
        with self.db.get_connection() as conn:
            conn.execute(
                "UPDATE outreach_queue SET recipient = ?, subject = ?, status = 'SENT' WHERE id = ?",
                (shared_recipient, "Enterprise Rent - quick note", q_a),
            )
            conn.execute(
                "UPDATE outreach_queue SET subject = ?, status = 'PENDING_APPROVAL' WHERE id != ? AND operator_id = ?",
                ("Other Lead", q_a, self.op_a_id),
            )
            conn.commit()

        listener = IMAPReplyListener()
        listener.db = self.db
        # Unrelated Admin/Op B subject must NOT pollute Op A's Enterprise Rent thread
        foreign_res = listener.process_incoming_reply(
            sender_email=shared_recipient,
            subject="Re: Commercial Estimation & Tenders - SKS Group",
            body="Thank you, will do.",
            operator_id=self.op_a_id,
            owner_username=self.op_a_user,
            tenant_id=self.op_a_id,
            message_id=f"<foreign-{self.tag}@mail.gmail.com>",
            require_lead_match=True,
        )
        self.assertTrue(foreign_res.get("skipped"))
        self.assertIsNone(foreign_res.get("matched_queue_id"))

        # Matching subject for Op A MUST sync & classify as INTERESTED (Hot Lead)
        own_res = listener.process_incoming_reply(
            sender_email=shared_recipient,
            subject="Re: Enterprise Rent - quick note",
            body="Please share a brief overview of your platform and how a quick chat next week works.",
            operator_id=self.op_a_id,
            owner_username=self.op_a_user,
            tenant_id=self.op_a_id,
            message_id=f"<own-{self.tag}@mail.gmail.com>",
            require_lead_match=True,
        )
        self.assertFalse(own_res.get("skipped"))
        self.assertEqual(own_res.get("matched_queue_id"), q_a)
        self.assertEqual(own_res.get("classification"), "INTERESTED")
        self.assertTrue(own_res.get("is_hot_lead"))

        # 3. Single-word operator signature capitalization
        draft = ReplyClassifier.draft_1click_response(
            sender_email=shared_recipient,
            company_name="Enterprise Rent",
            incoming_body="Please share an overview",
            sender_name="rabiyah",
        )
        self.assertIn("Rabiyah — ", draft)

        # 4. Operator template with 'Reply STOP to opt out.' must not get duplicate opt-out footer
        self.client.post("/api/templates", headers=self.headers_b, json={
            "title": f"OpB OptOut {self.tag}", "niche": "SaaS",
            "subject_template": "{{company_name}} - quick note",
            "body_template": "Hi {{company_name}},\nReply STOP to opt out.",
            "is_default": True,
        })
        rendered = self.tpl_mgr.match_and_render_template(
            operator_id=self.op_b_id, niche="SaaS", company_name="Acme", recipient_email="a@acme.com", country="Qatar",
        )
        self.assertEqual(rendered["body"].lower().count("reply"), 1)


class Test3ModeTrialMultiProviderAndExports(unittest.TestCase):
    """
    End-to-End verification for:
    - Complete 3-mode isolation ('google', 'bluebook', 'linkedin')
    - Default 2-day trial on Google Web, trial expiry dashboard lock (HTTP 403), Admin plan renewal unlock
    - Admin Bluebook/LinkedIn access toggles & operator mode lock (HTTP 403 -> 200)
    - FIX-QUOTA persisted daily scrape & send quotas
    - Multi-provider Inbox Rotator (Google/Gmail, Microsoft 365, Custom SMTP) + fallback host resolution
    - Spintax resolution ({Hi|Hello}) + DNS health check + 4-field Lead extraction ('N/A' phone)
    - Live .xlsx export scoped strictly by active workspace_mode
    - FIX-SCRAPE40 Serper multi-page pagination (60+ candidates) & Bluebook/LinkedIn scraping
    """

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.client = TestClient(cls.app)
        cls.db = get_db_engine()
        cls.mongo = get_mongo_engine()
        cls.gate = get_approval_gate()
        cls.rotator = get_inbox_rotator()
        cls.listener = get_reply_listener()
        cls.tpl_mgr = get_template_manager()

    def setUp(self):
        from auth.user_manager import get_user_manager
        self.um = get_user_manager()
        self.tag = uuid.uuid4().hex[:6]
        self.admin_id = f"adm_m3_{self.tag}"
        self.admin_user = f"adm_m3_{self.tag}"
        self.um.create_operator_account  # verify loaded
        with self.db.get_connection() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO users (id, username, password_hash, role, full_name, email, is_active, created_at)
                   VALUES (?, ?, 'x', 'admin', 'Master Test Admin', ?, 1, '2026-12-01 00:00:00')""",
                (self.admin_id, self.admin_user, f"{self.admin_user}@nexus.io"),
            )
            conn.commit()
        if self.mongo and self.mongo.db is not None:
            self.mongo.upsert_user({
                "id": self.admin_id, "username": self.admin_user, "role": "admin",
                "full_name": "Master Test Admin", "email": f"{self.admin_user}@nexus.io", "is_active": 1,
            })
        self.admin_headers = {
            "Authorization": f"Bearer {create_access_token(self.admin_id, self.admin_user, 'admin', 'Master Test Admin')}"
        }

        reg = self.um.register_user(
            username=f"op_m3_{self.tag}",
            password="Password123!",
            full_name="Mode3 Operator",
            email=f"op_m3_{self.tag}@example.com",
        )
        self.op_id = reg["user_id"]
        self.op_user = reg["username"]
        self.op_headers = {
            "Authorization": f"Bearer {create_access_token(self.op_id, self.op_user, 'operator', 'Mode3 Operator')}"
        }

    def tearDown(self):
        with self.db.get_connection() as conn:
            for tbl in ("outreach_queue", "inbox_replies", "mailbox_rotator", "service_templates", "suppressed_entities", "vault_leads"):
                conn.execute(f"DELETE FROM {tbl} WHERE operator_id LIKE 'op_m3_%' OR operator_id LIKE 'adm_m3_%' OR owner_username LIKE 'op_m3_%' OR owner_username LIKE 'adm_m3_%'")
            conn.execute("DELETE FROM users WHERE id LIKE 'op_m3_%' OR id LIKE 'adm_m3_%' OR username LIKE 'op_m3_%' OR username LIKE 'adm_m3_%'")
            conn.commit()
        if self.mongo and self.mongo.db is not None:
            for coll in ("outreach", "leads", "inbox_replies", "mailboxes", "service_templates", "logs"):
                self.mongo.db[coll].delete_many({"operator_id": {"$regex": "^(op_m3_|adm_m3_)"}})
            self.mongo.db["users"].delete_many({"$or": [{"id": self.op_id}, {"id": self.admin_id}]})

    def test_01_trial_defaults_expiry_lock_and_mode_access_toggles(self):
        # 1. New operator defaults to google mode, active 2-day trial, locked Bluebook/LinkedIn
        me = self.client.get("/api/auth/me", headers=self.op_headers)
        self.assertEqual(me.status_code, 200)
        prof = me.json()
        self.assertEqual(prof["default_mode"], "google")
        self.assertEqual(prof["trial_active"], 1)
        self.assertFalse(prof["bluebook_access"])
        self.assertFalse(prof["linkedin_access"])
        self.assertFalse(prof["is_expired"])

        # 2. Locked modes must reject /api/scrape with 403 MODE_LOCKED
        r_bb = self.client.post("/api/scrape", headers=self.op_headers, json={
            "workspace_mode": "bluebook", "country": "United States", "city": "Houston", "state": "Texas",
            "niche": "Electrical Contractor", "max_results": 5,
        })
        self.assertEqual(r_bb.status_code, 403)
        self.assertIn("MODE_LOCKED", r_bb.json()["detail"])

        r_li = self.client.post("/api/scrape", headers=self.op_headers, json={
            "workspace_mode": "linkedin", "country": "United States", "city": "Texas",
            "niche": "Construction", "max_results": 5,
        })
        self.assertEqual(r_li.status_code, 403)
        self.assertIn("MODE_LOCKED", r_li.json()["detail"])

        # 3. Admin toggles Bluebook & LinkedIn access ON -> operator /api/auth/me reflects unlocked
        t_bb = self.client.post(f"/api/operators/{self.op_id}/toggle-mode", headers=self.admin_headers, json={"mode": "bluebook", "enabled": True})
        self.assertEqual(t_bb.status_code, 200)
        self.assertTrue(t_bb.json()["bluebook_access"])

        t_li = self.client.post(f"/api/operators/{self.op_id}/toggle-mode", headers=self.admin_headers, json={"mode": "linkedin", "enabled": True})
        self.assertEqual(t_li.status_code, 200)
        self.assertTrue(t_li.json()["linkedin_access"])

        me2 = self.client.get("/api/auth/me", headers=self.op_headers).json()
        self.assertTrue(me2["bluebook_access"])
        self.assertTrue(me2["linkedin_access"])

        # 4. Expire trial via past expiry date -> dashboard operations blocked with HTTP 403 TRIAL_EXPIRED
        if self.mongo and self.mongo.db is not None:
            self.mongo.update_user(self.op_id, {
                "trial_expires_at": "2020-01-01 00:00:00",
                "expiry_date": "2020-01-01 00:00:00",
                "trial_status": "expired",
                "subscription_status": "none",
            })
        with self.db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET trial_expires_at = '2020-01-01 00:00:00', expiry_date = '2020-01-01 00:00:00', trial_status = 'expired', subscription_status = 'none' WHERE id = ?",
                (self.op_id,),
            )
            conn.commit()
        me_exp = self.client.get("/api/auth/me", headers=self.op_headers).json()
        self.assertTrue(me_exp["is_expired"])

        blocked_scrape = self.client.post("/api/scrape", headers=self.op_headers, json={
            "workspace_mode": "google", "country": "UK", "city": "London", "niche": "Builders", "max_results": 5,
        })
        self.assertEqual(blocked_scrape.status_code, 403)
        self.assertIn("TRIAL_EXPIRED", blocked_scrape.json()["detail"])

        blocked_disp = self.client.post("/api/outreach/dispatch-now", headers=self.op_headers, json={"workspace_mode": "google"})
        self.assertEqual(blocked_disp.status_code, 403)

        # 5. Admin extends subscription plan (+30d) -> unlocks dashboard immediately
        q_res = self.client.put(f"/api/operators/{self.op_id}/quotas", headers=self.admin_headers, json={
            "extend_days": 30, "daily_scrape_quota": 150, "daily_send_quota": 40,
        })
        self.assertEqual(q_res.status_code, 200)
        me_unlocked = self.client.get("/api/auth/me", headers=self.op_headers).json()
        self.assertFalse(me_unlocked["is_expired"])
        self.assertTrue(me_unlocked["has_active_plan"])

    def test_02_3mode_isolation_4fields_and_xlsx_export(self):
        import io
        from openpyxl import load_workbook

        # Unlock Bluebook & LinkedIn for operator
        self.client.post(f"/api/operators/{self.op_id}/toggle-mode", headers=self.admin_headers, json={"mode": "bluebook", "enabled": True})
        self.client.post(f"/api/operators/{self.op_id}/toggle-mode", headers=self.admin_headers, json={"mode": "linkedin", "enabled": True})

        # Queue 1 lead in each mode (including phone='N/A' case and populated phone case)
        g_q = self.gate.queue_outreach(
            lead_id=f"l_g_{self.tag}", company_name="GoogleCo Builders", recipient=f"g_{self.tag}@googleco.com",
            country="United Kingdom", niche="Construction", operator_id=self.op_id, owner_username=self.op_user,
            tenant_id=self.op_id, workspace_mode="google", website_url="https://googleco.com", phone_number="N/A",
        )
        b_q = self.gate.queue_outreach(
            lead_id=f"l_b_{self.tag}", company_name="Texas Steel Electric", recipient=f"bb_{self.tag}@txsteel.com",
            country="United States", niche="Electrical", operator_id=self.op_id, owner_username=self.op_user,
            tenant_id=self.op_id, workspace_mode="bluebook", website_url="https://txsteel.com", phone_number="(713) 555-0142",
        )
        li_q = self.gate.queue_outreach(
            lead_id=f"l_li_{self.tag}", company_name="LinkedInGC Corp", recipient=f"li_{self.tag}@linkedingc.com",
            country="United States", niche="Estimating", operator_id=self.op_id, owner_username=self.op_user,
            tenant_id=self.op_id, workspace_mode="linkedin", website_url="https://linkedin.com/company/linkedingc", phone_number="N/A",
        )
        self.assertTrue(g_q.get("queue_id") and b_q.get("queue_id") and li_q.get("queue_id"))

        # Verify strict isolation on /api/kanban/leads and /api/outreach/pending per workspace_mode
        for mode_name, expected_rec, expected_phone in [
            ("google", f"g_{self.tag}@googleco.com", "N/A"),
            ("bluebook", f"bb_{self.tag}@txsteel.com", "(713) 555-0142"),
            ("linkedin", f"li_{self.tag}@linkedingc.com", "N/A"),
        ]:
            k_res = self.client.get(f"/api/kanban/leads?workspace_mode={mode_name}", headers=self.op_headers).json()
            p_res = self.client.get(f"/api/outreach/pending?workspace_mode={mode_name}", headers=self.op_headers).json()
            self.assertEqual([x["recipient"] for x in k_res], [expected_rec])
            self.assertEqual([x["recipient"] for x in p_res], [expected_rec])
            self.assertTrue(bool(k_res[0]["website_url"]))
            self.assertEqual(k_res[0]["phone_number"], expected_phone)

            # Verify live .xlsx export scoped to workspace_mode with all 4 columns + real Excel workbook
            xlsx_resp = self.client.get(f"/api/leads/export?format=xlsx&workspace_mode={mode_name}", headers=self.op_headers)
            self.assertEqual(xlsx_resp.status_code, 200)
            self.assertIn("spreadsheetml", xlsx_resp.headers.get("content-type", ""))
            wb = load_workbook(io.BytesIO(xlsx_resp.content))
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
            self.assertEqual(len(rows), 2)
            self.assertEqual(list(rows[0][:4]), ["Email Address", "Company / Website Name", "Website URL", "Contact / Phone Number"])
            self.assertEqual(rows[1][0], expected_rec)
            self.assertEqual(rows[1][3], expected_phone)

    def test_03_multi_provider_mailboxes_spintax_and_daily_quotas(self):
        from core.outreach.inbox_rotator import detect_mailbox_provider, build_smtp_candidates, build_imap_candidates

        # 1. Provider detection & Microsoft 365 + Custom SMTP defaults
        self.assertEqual(detect_mailbox_provider("user@outlook.com"), "microsoft365")
        self.assertEqual(detect_mailbox_provider("Jason@professionalestimate.com"), "custom_smtp")
        smtp_m365 = build_smtp_candidates("ops@contoso.com", provider="microsoft365")
        self.assertEqual(smtp_m365[0], ("smtp.office365.com", 587))
        smtp_cust = build_smtp_candidates("Jason@professionalestimate.com", provider="custom_smtp")
        self.assertTrue(any(h == "mail.professionalestimate.com" for h, _ in smtp_cust))
        imap_m365 = build_imap_candidates("ops@contoso.com", provider="microsoft365")
        self.assertEqual(imap_m365[0], ("outlook.office365.com", 993))

        # Enroll Custom SMTP & Microsoft 365 without webhook_url
        mb_cust = self.client.post("/api/mailboxes", headers=self.op_headers, json={
            "email_address": f"jason-{self.tag}@professionalestimate.com",
            "display_name": "Jason Custom SMTP",
            "provider": "custom_smtp",
            "workspace_mode": "bluebook",
            "smtp_password": "CustomPassword123!",
        })
        self.assertEqual(mb_cust.status_code, 200)
        self.assertEqual(mb_cust.json()["provider"], "custom_smtp")
        self.assertEqual(mb_cust.json()["workspace_mode"], "bluebook")

        mb_m365 = self.client.post("/api/mailboxes", headers=self.op_headers, json={
            "email_address": f"m365-{self.tag}@contoso.onmicrosoft.com",
            "display_name": "M365 Desk",
            "provider": "microsoft365",
            "workspace_mode": "google",
            "smtp_password": "M365AppPassword!",
        })
        self.assertEqual(mb_m365.status_code, 200)
        self.assertEqual(mb_m365.json()["smtp_host"], "graph.microsoft.com")
        self.assertEqual(mb_m365.json()["smtp_port"], 443)
        self.assertEqual(mb_m365.json()["imap_host"], "graph.microsoft.com")
        self.assertEqual(mb_m365.json()["imap_port"], 443)
        self.assertEqual(mb_m365.json()["webhook_url"], "")

        # Mode-scoped mailbox list filtering
        google_mbs = self.client.get("/api/outreach/mailboxes?workspace_mode=google", headers=self.op_headers).json()
        bb_mbs = self.client.get("/api/outreach/mailboxes?workspace_mode=bluebook", headers=self.op_headers).json()
        self.assertEqual(len(google_mbs), 1)
        self.assertEqual(len(bb_mbs), 1)

        # 2. Spintax deterministic resolution
        rendered = self.tpl_mgr.resolve_spintax("{Hi|Hello} team at {Acme|Corp}", seed="lead-42")
        self.assertNotIn("{", rendered)
        self.assertEqual(rendered, self.tpl_mgr.resolve_spintax("{Hi|Hello} team at {Acme|Corp}", seed="lead-42"))

        # 3. FIX-QUOTA persisted daily scrape & send enforcement
        self.client.put(f"/api/operators/{self.op_id}/quotas", headers=self.admin_headers, json={
            "daily_scrape_quota": 2, "daily_send_quota": 1,
        })
        q1 = self.um.check_and_consume_quota(self.op_id, "scrape", 2, consume=True)
        self.assertEqual(q1["remaining"], 0)
        r_over = self.client.post("/api/scrape", headers=self.op_headers, json={
            "workspace_mode": "google", "country": "UK", "city": "London", "niche": "Builders", "max_results": 5,
        })
        self.assertEqual(r_over.status_code, 429)
        self.assertIn("DAILY_QUOTA_EXCEEDED", r_over.json()["detail"])

    def test_04_scrape40_serper_pagination_and_bluebook_linkedin_discovery(self):
        import asyncio
        from core.agents.scraper_agent import SearchDiscoveryAgent

        agent = SearchDiscoveryAgent()
        agent.serper_api_key = "fake-serper-key"

        async def _fake_serper_search(query, country, page, client, num=20, is_cancelled=None):
            start_idx = (page - 1) * 10
            if "thebluebook.com" in query:
                return [{"link": f"https://www.thebluebook.com/iProView/{start_idx + i}", "title": f"BB Co {i}", "snippet": "Call (713) 555-0199"} for i in range(10)]
            if "linkedin.com" in query:
                return [{"link": f"https://www.linkedin.com/company/co-{start_idx + i}", "title": f"LI Co {i}", "snippet": "info@ltest.com"} for i in range(10)]
            return [{"link": f"https://domain-{page}-{i}-{abs(hash(query)) % 9999}.com", "title": f"Co {i}", "snippet": ""} for i in range(10)]

        async def _fake_places(*args, **kwargs):
            return []

        async def _run():
            with patch.object(agent, "check_api_key", return_value="fake-serper-key"), \
                 patch.object(agent, "query_serper_search", side_effect=_fake_serper_search), \
                 patch.object(agent, "query_serper_places", side_effect=_fake_places):
                g_urls = await agent.discover_candidate_urls(
                    queries=["commercial contractors london uk"], limit=60, country="UK", city="London",
                    niche="Construction", workspace_mode="google",
                )
                bb_urls = await agent.discover_candidate_urls(
                    queries=None, limit=40, country="United States", city="Houston", state="Texas",
                    niche="Electrical", workspace_mode="bluebook",
                )
                li_urls = await agent.discover_candidate_urls(
                    queries=None, limit=40, country="United States", city="Texas",
                    niche="Construction", workspace_mode="linkedin", linkedin_target_type="company", job_title="Estimator",
                )
                return g_urls, bb_urls, li_urls

        g_urls, bb_urls, li_urls = asyncio.run(_run())
        self.assertGreaterEqual(len(g_urls), 60)
        self.assertGreaterEqual(len(bb_urls), 30)
        self.assertTrue(all("thebluebook.com" in u for u in bb_urls))
        self.assertGreaterEqual(len(li_urls), 30)
        self.assertTrue(all("linkedin.com" in u for u in li_urls))

    def test_05_bluebook_403_recovery_serper_retries_linkedin_accuracy_and_phone_dedup(self):
        import asyncio
        import httpx
        from core.agents.scraper_agent import SearchDiscoveryAgent, SerperAPIError, _dedupe_phones
        from core.models import Lead, ScrapedEmail, EmailTier

        # 1. Phone deduplication by trailing digits
        self.assertEqual(
            _dedupe_phones(["(713) 555-0142", "713-555-0142", "+1 713.555.0142", "(214) 555-0199"]),
            ["(713) 555-0142", "(214) 555-0199"],
        )

        # 2. Expanded LinkedIn query builder supports custom targets & clean Bluebook fallback without city
        bb_qs = SearchDiscoveryAgent.build_bluebook_queries("Electrical", "", "Texas")
        self.assertTrue(any("thebluebook.com Electrical Texas" in q for q in bb_qs))
        li_exec = SearchDiscoveryAgent.build_linkedin_queries("executives", "", "Construction", "Texas, United States")
        self.assertTrue(any("site:linkedin.com/in" in q and "CEO" in q for q in li_exec))
        li_cust = SearchDiscoveryAgent.build_linkedin_queries("Structural Engineers", "", "Construction", "Texas")
        self.assertTrue(any("Structural Engineers" in q for q in li_cust))

        # 3. Serper retry + non-blank ReadTimeout error + HTTP 400 num=20->10 fallback
        agent = SearchDiscoveryAgent(timeout_seconds=12.0)
        call_count = {"n": 0}

        class _FakeResp:
            def __init__(self, code, data, text=""):
                self.status_code = code
                self._data = data
                self.text = text

            def json(self):
                return self._data

        class _FakeClient:
            def __init__(self, mode):
                self.mode = mode

            async def post(self, url, json=None, headers=None, timeout=None):
                call_count["n"] += 1
                if self.mode == "retry_400" and json.get("num", 10) > 10:
                    return _FakeResp(400, {}, "Max num is 10")
                if self.mode == "retry_ok":
                    if call_count["n"] == 1:
                        raise httpx.ReadTimeout("")
                    return _FakeResp(200, {"organic": [{"link": "https://www.thebluebook.com/iProView/1", "title": "Apex Electric | The Blue Book", "snippet": ""}]})
                if self.mode == "always_timeout":
                    raise httpx.ReadTimeout("")
                return _FakeResp(200, {"organic": [{"link": "https://acme.com", "title": "Acme", "snippet": ""}]})

        async def _run_serper_resilience():
            with patch.object(agent, "check_api_key", return_value="k"), \
                 patch("asyncio.sleep", return_value=None):
                items_ok = await agent.query_serper_search("site:thebluebook.com Electrical Texas", "United States", 1, _FakeClient("retry_ok"))
                self.assertEqual(len(items_ok), 1)

                items_400 = await agent.query_serper_search("site:thebluebook.com Electrical Texas", "United States", 1, _FakeClient("retry_400"), num=20)
                self.assertEqual(len(items_400), 1)

                err_caught = ""
                try:
                    await agent.query_serper_search("test query", "United States", 1, _FakeClient("always_timeout"))
                except SerperAPIError as se:
                    err_caught = str(se)
                self.assertIn("ReadTimeout", err_caught)
                self.assertFalse(err_caught.endswith(": "))

        asyncio.run(_run_serper_resilience())

        # 4. Bluebook 403 recovery + LinkedIn canonical URL + clean non-duplicated location
        from core.agents.scraper_agent import PriorityEmailFinder
        scraper = DeepScraperAgent()
        ranked_mock = PriorityEmailFinder.rank_emails(["estimating@apexelectric.com"], page_source="https://apexelectric.com")
        fake_site_lead = Lead(
            company_name="Apex Electric",
            domain="apexelectric.com",
            website_url="https://apexelectric.com",
            target_country="United States",
            target_city="Houston",
            industry_niche="Electrical",
            primary_email="estimating@apexelectric.com",
            primary_email_tier=EmailTier.TIER_1_ESTIMATING,
            priority_score=95,
            all_emails=ranked_mock,
            phone_numbers=["(713) 555-0142", "713-555-0142"],
        )

        async def _fake_bb_search(query, country, page, client, num=20, is_cancelled=None):
            if "apex electric" in query.lower():
                return [{"link": "https://apexelectric.com", "title": "Apex Electric Official", "snippet": "info@apexelectric.com"}]
            return []

        async def _run_modes():
            with patch.object(agent, "query_serper_search", side_effect=_fake_bb_search), \
                 patch.object(scraper, "scrape_url", side_effect=lambda *args, **kwargs: fake_site_lead.model_copy(deep=True)):
                bb_lead = await scraper._scrape_bluebook_candidate(
                    url="https://www.thebluebook.com/iProView/12345",
                    discovery_agent=agent,
                    country="United States",
                    city="Houston",
                    niche="Electrical",
                    known_metadata={"title": "Apex Electric - The Blue Book", "phone": "713.555.0142", "snippet": ""},
                )
                li_lead = await scraper._scrape_linkedin_candidate(
                    url="https://uk.linkedin.com/company/apex-electric/about?trk=foo",
                    discovery_agent=agent,
                    country="United States",
                    city="United States",
                    niche="Electrical",
                    known_metadata={"title": "Apex Electric | LinkedIn", "phone": "(713) 555-0142", "snippet": "Call 713-555-0142"},
                )
                return bb_lead, li_lead

        bb_lead, li_lead = asyncio.run(_run_modes())
        self.assertIsNotNone(bb_lead)
        self.assertEqual(bb_lead.workspace_mode, "bluebook")
        self.assertEqual(bb_lead.phone_numbers, ["713.555.0142"])
        self.assertEqual(bb_lead.primary_email, "estimating@apexelectric.com")
        self.assertIsNotNone(li_lead)
        self.assertEqual(li_lead.workspace_mode, "linkedin")
        self.assertEqual(li_lead.website_url, "https://www.linkedin.com/company/apex-electric")
        self.assertEqual(li_lead.target_country, "United States")
        self.assertEqual(li_lead.target_city, "")
        self.assertEqual(li_lead.phone_numbers, ["(713) 555-0142"])

    def test_06_hygiene_recalibration_and_exact_above_50_lead_delivery(self):
        import asyncio
        import re
        import dns.exception
        import dns.resolver
        from urllib.parse import urlparse
        from core.agents.scraper_agent import SearchDiscoveryAgent
        from core.hygiene.lead_validator import LeadValidationFilter
        from core.hygiene.zero_bounce_shield import ZeroBounceHygieneShield
        from core.outreach.mx_verifier import verify_mx_record
        from api.routes import _run_scrape_job, ScrapeRequest, _scrape_jobs

        # 1. Valid role-based B2B emails pass while true system/junk stay blocked
        for ok_em in ("admin@apexelectric.com", "careers@apexelectric.com", "press@apexelectric.com", "estimating@apexelectric.com", "office@apexelectric.com"):
            ok, cl, rsn = LeadValidationFilter.sanitize_and_validate_email(ok_em, "apexelectric.com")
            self.assertTrue(ok, f"{ok_em} should pass sanitize: {rsn}")
            allow, b_rsn = LeadValidationFilter.check_role_and_domain_blocker(ok_em, "apexelectric.com")
            self.assertTrue(allow, f"{ok_em} should pass blocker: {b_rsn}")
        for bad_em in ("noreply@apexelectric.com", "nosub_99@apexelectric.com", "bounce@apexelectric.com", "you@company.com"):
            ok, _, _ = LeadValidationFilter.sanitize_and_validate_email(bad_em, "apexelectric.com")
            self.assertFalse(ok, f"{bad_em} must still be rejected")

        # Valid contractor domains containing partial words are NOT false-blocked
        self.assertFalse(LeadValidationFilter.is_off_niche_domain("newsonconstruction.com")[0])
        self.assertFalse(LeadValidationFilter.is_off_niche_domain("homepreview.com")[0])
        self.assertTrue(LeadValidationFilter.is_off_niche_domain("techreviews.com")[0])
        self.assertTrue(LeadValidationFilter.is_off_niche_domain("sqmagazine.com")[0])

        # 2. DNS timeout fail-open alignment & RFC 5321 A-record fallback
        shield = ZeroBounceHygieneShield(log_to_db=False)
        with patch("dns.resolver.Resolver.resolve", side_effect=dns.resolver.LifetimeTimeout()):
            ok_dns, hosts, _ = shield.verify_stage_2_mx("slow-dns-test.com")
            self.assertTrue(ok_dns)
            self.assertTrue(hosts)
        with patch("dns.resolver.resolve", side_effect=[dns.resolver.NoAnswer(), ["203.0.113.10"]]):
            mx_a = verify_mx_record("a-fallback-test.com", timeout=2)
            self.assertTrue(mx_a["deliverable"])

        # 3. >50 target (limit=60) exact delivery across all 3 modes & Admin/Operator isolation
        tag = uuid.uuid4().hex[:6]
        adm_id = f"adm_60_{tag}"
        adm_user = f"adm60_{tag}"
        op_id = f"op_60_{tag}"
        op_user = f"op60_{tag}"

        class _Resp:
            def __init__(self, url, code, html):
                self.url = url
                self.status_code = code
                self.text = html
                self.headers = {"content-type": "text/html"}

        async def _fake_get(client_self, url, *args, **kwargs):
            u = str(url).lower()
            if "thebluebook.com" in u:
                return _Resp(url, 403, "<html><title>403 Forbidden</title></html>")
            if "linkedin.com" in u:
                return _Resp(url, 999, "<html><title>Sign In</title></html>")
            p = urlparse(str(url))
            dom = p.netloc.replace("www.", "")
            num_matches = [int(seg) for seg in re.findall(r"\d+", dom)]
            num = num_matches[-1] if num_matches else 1
            if num % 3 == 0:
                return _Resp(url, 200, f"<html><title>Summit MEP Group {num}</title><body><p>Interior Fit-Out & MEP</p><a href='mailto:admin@{dom}'>admin@{dom}</a></body></html>")
            if num % 3 == 1 and "contact" not in (p.path or ""):
                return _Resp(url, 200, f"<html><title>Premier Builders {num}</title><body><a href='/contact'>Contact</a></body></html>")
            return _Resp(url, 200, f"<html><title>Builders {num}</title><body><p>Estimating</p><a href='mailto:estimating@{dom}'>estimating@{dom}</a></body></html>")

        async def _fake_search(search_self, query, country, page, client, num=20, is_cancelled=None):
            ql = query.lower()
            if "official website" in ql or "email contact" in ql:
                digs = [w for w in ql.split() if w.isdigit()]
                if digs:
                    n = int(digs[0])
                    dom = f"c60-{tag}-{n:04d}.com"
                    return [{"link": f"https://{dom}", "title": f"Builder {n}", "snippet": f"estimating@{dom}"}]
                return []
            # Simulate distinct pages across cities/synonyms so multi-wave pagination can fulfill limit=60 even after Wave-1 duplicates
            q_offset = 0
            for idx_city, city_tok in enumerate(("dallas", "austin", "san antonio", "fort worth", "el paso", "united states"), 1):
                if city_tok in ql:
                    q_offset = idx_city * 100
                    break
            if q_offset == 0:
                for idx_syn, syn_tok in enumerate(("building contractor", "general contractor", "electrical engineering", "commercial electrician", "power systems", "mep contractor"), 1):
                    if syn_tok in ql:
                        q_offset = 700 + idx_syn * 100
                        break
            start = q_offset + (page - 1) * 10 + 1
            if "thebluebook.com" in ql or "thebluebook" in ql:
                return [{"link": f"https://www.thebluebook.com/iProView/{60000+i}", "title": f"Builder {i} | The Blue Book", "snippet": "(713) 555-0190"} for i in range(start, start + 10)]
            if "linkedin.com" in ql:
                return [{"link": f"https://www.linkedin.com/company/builder-{tag}-{i}", "title": f"Builder {i} | LinkedIn", "snippet": f"info@c60-{tag}-{i:04d}.com"} for i in range(start, start + 10)]
            return [{"link": f"https://c60-{tag}-{i:04d}.com", "title": f"Builder {i}", "snippet": "Commercial Construction"} for i in range(start, start + 10)]

        async def _run_three():
            with patch.object(SearchDiscoveryAgent, "check_api_key", return_value="test_k"), \
                 patch.object(SearchDiscoveryAgent, "query_serper_places", return_value=[]), \
                 patch.object(SearchDiscoveryAgent, "query_serper_search", new=_fake_search), \
                 patch("httpx.AsyncClient.get", new=_fake_get), \
                 patch("api.routes.verify_mx_record", return_value={"has_mx": True, "deliverable": True}), \
                 patch("core.hygiene.zero_bounce_shield.ZeroBounceHygieneShield.verify_stage_2_mx", return_value=(True, ["mx.test.com"], "OK")), \
                 patch("core.hygiene.zero_bounce_shield.ZeroBounceHygieneShield.verify_stage_3_smtp_ping", return_value=(None, None, "Blocked")):

                for mode, oid, oun, kw in [
                    ("google", adm_id, adm_user, {"country": "United States", "city": "Houston", "region": "North America", "niche": "Commercial Construction"}),
                    ("bluebook", adm_id, adm_user, {"country": "United States", "state": "Texas", "city": "Houston", "region": "North America", "niche": "Electrical Contractor"}),
                    ("linkedin", op_id, op_user, {"country": "United States", "state": "Texas", "city": "Houston", "region": "North America", "niche": "Commercial Construction", "linkedin_target_type": "company", "job_title": "Estimator"}),
                ]:
                    jid = f"t60_{mode}_{tag}"
                    _scrape_jobs[jid] = {"job_id": jid, "status": "RUNNING", "progress": {}}
                    req = ScrapeRequest(max_results=60, workspace_mode=mode, **kw)
                    await _run_scrape_job(jid, req, op_id=oid, owner_username=oun, tenant_id=oid)
                    res = _scrape_jobs[jid]["result"]
                    self.assertEqual(res["verified_count"], 60, f"Expected exact 60 leads in {mode}, got {res['verified_count']}")
                    _scrape_jobs.pop(jid, None)

        try:
            asyncio.run(_run_three())
            adm_bb = self.gate.get_all_queue_items(operator_id=adm_id, owner_username=adm_user, is_admin=True, workspace_mode="bluebook")
            adm_li = self.gate.get_all_queue_items(operator_id=adm_id, owner_username=adm_user, is_admin=True, workspace_mode="linkedin")
            op_bb = self.gate.get_all_queue_items(operator_id=op_id, owner_username=op_user, is_admin=False, workspace_mode="bluebook")
            op_li = self.gate.get_all_queue_items(operator_id=op_id, owner_username=op_user, is_admin=False, workspace_mode="linkedin")
            self.assertEqual(len(adm_bb), 60)
            self.assertEqual(len(adm_li), 0)
            self.assertEqual(len(op_bb), 0)
            self.assertEqual(len(op_li), 60)
        finally:
            with self.db.get_connection() as conn:
                for tbl in ("outreach_queue", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id IN (?, ?)", (adm_id, op_id))
                conn.execute("DELETE FROM dedup_registry WHERE owner_username IN (?, ?)", (adm_user, op_user))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("outreach", "leads"):
                    self.mongo.db[coll].delete_many({"operator_id": {"$in": [adm_id, op_id]}})

    def test_07_mongo_scope_filter_owner_username_and_serper_free_tier_queries(self):
        import asyncio
        from database.mongo_engine import MongoDatabaseEngine
        from core.agents.localization_engine import LocalizationEngine
        from core.agents.scraper_agent import SearchDiscoveryAgent

        # 1. MongoDatabaseEngine.build_scope_filter accepts owner_username cleanly and never returns {} when identity passed
        flt = MongoDatabaseEngine.build_scope_filter(operator_id="op_xyz", owner_username="Huddair_Op")
        self.assertIn("$or", flt)
        flat_txt = str(flt)
        self.assertIn("op_xyz", flat_txt)
        self.assertIn("huddair_op", flat_txt)
        self.assertEqual(MongoDatabaseEngine.build_scope_filter(), {})

        # 2. LocalizationEngine produces clean free-tier-safe queries for niches containing '&'
        loc_qs = LocalizationEngine.generate_localized_queries("United States", "Houston", "Plumbing & Mechanical")
        self.assertGreaterEqual(len(loc_qs), 5)
        for item in loc_qs:
            q_str = item["query"]
            self.assertNotIn("&", q_str)
            self.assertNotIn('"', q_str)
            self.assertNotIn(" OR ", q_str)
            self.assertNotIn("site:", q_str)

        # 3. to_simple_query strips '&' + quotes cleanly and query_serper_search auto-retries 400 free-tier queries
        cleaned_simple = SearchDiscoveryAgent.to_simple_query('Plumbing & Mechanical contractors "Houston" contact email')
        self.assertEqual(cleaned_simple, "Plumbing Mechanical contractors Houston contact email")

        agent = SearchDiscoveryAgent(serper_api_key="test_k", query_mode="auto")
        seen_q = []

        class _R:
            def __init__(self, code, data, text=""):
                self.status_code = code
                self._data = data
                self.text = text

            def json(self):
                return self._data

        class _C:
            async def post(self, url, json=None, headers=None, timeout=None):
                q_sent = (json or {}).get("q", "")
                seen_q.append(q_sent)
                if "&" in q_sent or '"' in q_sent:
                    return _R(400, {}, '{"message": "Query pattern not allowed for free accounts"}')
                return _R(200, {"organic": [{"link": "https://houstonplumbing.com", "title": "Houston Plumbing", "snippet": "info@houstonplumbing.com"}]})

        items = asyncio.run(
            agent.query_serper_search(
                'Plumbing & Mechanical contractors "Houston" contact email',
                "United States",
                page=1,
                client=_C(),
                num=20,
            )
        )
        self.assertEqual(len(items), 1)
        self.assertTrue(agent._free_tier_fallback_active)
        self.assertEqual(seen_q[-1], "Plumbing Mechanical contractors Houston contact email")

    def test_08_cfemail_snippet_recovery_credit_safe_caps_and_mongo_persistence(self):
        import asyncio
        import re
        from urllib.parse import urlparse
        from core.agents.scraper_agent import DeepScraperAgent, SearchDiscoveryAgent
        from core.hygiene.zero_bounce_shield import ZeroBounceHygieneShield
        from core.models import HygieneReport, HygieneStatus
        from api.routes import (
            _run_scrape_job, ScrapeRequest, _scrape_jobs,
            _register_job, _update_job, _get_job, _is_job_cancelled,
        )

        # 1. Decode Cloudflare data-cfemail + obfuscated [at]/[dot] emails
        target_em = "bids@cfcontractor.com"
        cf_key = 0x42
        cf_hex = f"{cf_key:02x}" + "".join(f"{ord(ch) ^ cf_key:02x}" for ch in target_em)
        scraper = DeepScraperAgent()
        html_cf = f"""
        <html><title>CF Contractor LLC</title><body>
          <p>Commercial Builders &amp; Electrical</p>
          <a href="/cdn-cgi/l/email-protection#{cf_hex}">Email</a>
          <p>Backup: estimating (at) cfcontractor [dot] com.</p>
        </body></html>
        """
        lead_cf = scraper.parse_html_content(html_cf, "https://cfcontractor.com", country="United States", city="Houston", niche="Electrical")
        self.assertIsNotNone(lead_cf)
        extracted_set = {e.email.lower() for e in lead_cf.all_emails}
        self.assertIn("bids@cfcontractor.com", extracted_set)
        self.assertIn("estimating@cfcontractor.com", extracted_set)

        # 2. Serper snippet fallback when site blocks with HTTP 403
        class _Resp:
            def __init__(self, url, code, html):
                self.url = url
                self.status_code = code
                self.text = html
                self.headers = {"content-type": "text/html"}

        async def _run_snippet_fb():
            with patch("httpx.AsyncClient.get", return_value=_Resp("https://jsblocked-elec.com", 403, "<html>403</html>")):
                return await scraper.scrape_url(
                    url="https://jsblocked-elec.com",
                    country="United States",
                    city="Dallas",
                    niche="Electrical",
                    known_metadata={"title": "JS Blocked Electric", "snippet": "Call (214) 555-0188 or email office@jsblocked-elec.com"},
                )

        fb_lead = asyncio.run(_run_snippet_fb())
        self.assertIsNotNone(fb_lead)
        self.assertEqual(fb_lead.primary_email, "office@jsblocked-elec.com")
        self.assertEqual(fb_lead.phone_numbers, ["(214) 555-0188"])

        # 3. Credit-safe discovery caps & exact arbitrary counts (limit=5 and limit=17 across Admin & Operator)
        tag = uuid.uuid4().hex[:6]
        adm_id = f"adm_cap_{tag}"
        adm_user = f"admcap_{tag}"
        op_id = f"op_cap_{tag}"
        op_user = f"opcap_{tag}"

        async def _fake_get_cap(client_self, url, *args, **kwargs):
            u = str(url).lower()
            if "thebluebook.com" in u:
                return _Resp(url, 403, "<html><title>403</title></html>")
            p = urlparse(str(url))
            dom = p.netloc.replace("www.", "")
            return _Resp(url, 200, f"<html><title>Cap Builder</title><body><a href='mailto:estimating@{dom}'>Email</a></body></html>")

        async def _fake_search_cap(search_self, query, country, page, client, num=20, is_cancelled=None):
            ql = query.lower()
            if "official website" in ql or "email contact" in ql:
                digs = [w for w in ql.split() if w.isdigit()]
                if digs:
                    n = int(digs[0])
                    dom = f"cap-{tag}-{n:04d}.com"
                    return [{"link": f"https://{dom}", "title": f"Cap Builder {n}", "snippet": f"estimating@{dom}"}]
                return []
            start = (page - 1) * 10 + 1
            if "thebluebook.com" in ql or "thebluebook" in ql:
                return [{"link": f"https://www.thebluebook.com/iProView/{70000+i}", "title": f"Cap Builder {i} | The Blue Book", "snippet": ""} for i in range(start, start + 10)]
            return [{"link": f"https://cap-{tag}-{i:04d}.com", "title": f"Cap Builder {i}", "snippet": ""} for i in range(start, start + 10)]

        async def _run_caps():
            with patch.object(SearchDiscoveryAgent, "check_api_key", return_value="test_k"), \
                 patch.object(SearchDiscoveryAgent, "query_serper_places", return_value=[]), \
                 patch.object(SearchDiscoveryAgent, "query_serper_search", new=_fake_search_cap), \
                 patch("httpx.AsyncClient.get", new=_fake_get_cap), \
                 patch("api.routes.verify_mx_record", return_value={"has_mx": True, "deliverable": True}), \
                 patch("core.hygiene.zero_bounce_shield.ZeroBounceHygieneShield.verify_stage_2_mx", return_value=(True, ["mx.test.com"], "OK")), \
                 patch("core.hygiene.zero_bounce_shield.ZeroBounceHygieneShield.verify_stage_3_smtp_ping", return_value=(None, None, "Blocked")):

                # Small limit=5 must NOT discover 60-100+ domains
                jid5 = f"cap5_{tag}"
                _register_job(jid5, adm_id)
                req5 = ScrapeRequest(max_results=5, workspace_mode="google", country="United States", city="Houston", region="North America", niche="Electrical")
                await _run_scrape_job(jid5, req5, op_id=adm_id, owner_username=adm_user, tenant_id=adm_id)
                res5 = _scrape_jobs[jid5]["result"]
                self.assertEqual(res5["verified_count"], 5)
                self.assertLessEqual(res5["scraped_count"], 15)

                # Arbitrary limit=17 for Operator in Bluebook mode
                jid17 = f"cap17_{tag}"
                _register_job(jid17, op_id)
                req17 = ScrapeRequest(max_results=17, workspace_mode="bluebook", country="United States", state="Texas", city="Houston", region="North America", niche="Electrical")
                await _run_scrape_job(jid17, req17, op_id=op_id, owner_username=op_user, tenant_id=op_id)
                res17 = _scrape_jobs[jid17]["result"]
                self.assertEqual(res17["verified_count"], 17)
                self.assertLessEqual(res17["scraped_count"], 51)
                return jid5, jid17

        jid5, jid17 = asyncio.run(_run_caps())
        try:
            # 4. MongoDB scrape_jobs & hygiene_logs persistence survives local dict eviction
            if self.mongo and self.mongo.db is not None:
                _scrape_jobs.pop(jid17, None)
                restored_job = _get_job(jid17)
                self.assertEqual(restored_job.get("status"), "COMPLETED")
                _register_job(f"cxl_{tag}", op_id)
                _update_job(f"cxl_{tag}", cancelled=True, status="CANCELLED")
                _scrape_jobs.pop(f"cxl_{tag}", None)
                with patch.object(self.mongo, "is_live_mongo", return_value=True):
                    self.assertTrue(_is_job_cancelled(f"cxl_{tag}"))

                shield = ZeroBounceHygieneShield(log_to_db=False)
                shield._record_audit(HygieneReport(
                    email=f"audit_{tag}@cfcontractor.com",
                    status=HygieneStatus.VERIFIED,
                    stage_1_syntax_valid=True,
                    stage_2_mx_valid=True,
                ))
                h_doc = self.mongo.db["hygiene_logs"].find_one({"email": f"audit_{tag}@cfcontractor.com"})
                self.assertIsNotNone(h_doc)
        finally:
            _scrape_jobs.pop(jid5, None)
            _scrape_jobs.pop(jid17, None)
            with self.db.get_connection() as conn:
                for tbl in ("outreach_queue", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id IN (?, ?)", (adm_id, op_id))
                conn.execute("DELETE FROM dedup_registry WHERE owner_username IN (?, ?)", (adm_user, op_user))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("outreach", "leads"):
                    self.mongo.db[coll].delete_many({"operator_id": {"$in": [adm_id, op_id]}})
                self.mongo.db["scrape_jobs"].delete_many({"job_id": {"$in": [jid5, jid17, f"cxl_{tag}"]}})
                self.mongo.db["hygiene_logs"].delete_many({"email": f"audit_{tag}@cfcontractor.com"})

    def test_09_hygiene_exclusions_linkedin_org_name_and_bluebook_speed_exact_yield(self):
        import asyncio
        from urllib.parse import urlparse
        from core.agents.scraper_agent import DeepScraperAgent, SearchDiscoveryAgent
        from api.routes import _run_scrape_job, ScrapeRequest, _scrape_jobs, _register_job

        scraper = DeepScraperAgent()

        # 1. Privacy/Sitemap title falls back to domain brand; listicle blog article is skipped
        html_priv = """
        <html><title>Privacy Notice | Sitemap</title><body>
          <p>Commercial Electrical Contracting</p>
          <a href="mailto:privacy@acme-electric.com">privacy@acme-electric.com</a>
          <a href="mailto:pir@acme-electric.com">pir@acme-electric.com</a>
          <a href="mailto:ir@acme-electric.com">ir@acme-electric.com</a>
          <a href="mailto:legal@acme-electric.com">legal@acme-electric.com</a>
          <a href="mailto:person@acme-electric.com">person@acme-electric.com</a>
          <a href="mailto:alexmartinez.com@gmail.com">alexmartinez.com@gmail.com</a>
          <a href="mailto:facilities@state.edu">facilities@state.edu</a>
          <a href="mailto:estimating@acme-electric.com">estimating@acme-electric.com</a>
          <a href="mailto:sales@acme-electric.com">sales@acme-electric.com</a>
          <a href="mailto:office@acme-electric.com">office@acme-electric.com</a>
        </body></html>
        """
        lead_priv = scraper.parse_html_content(
            html_priv, "https://acme-electric.com/privacy-policy", country="United States", city="Houston", niche="Electrical"
        )
        self.assertIsNotNone(lead_priv)
        self.assertEqual(lead_priv.company_name, "Acme Electric")
        found_ems = {e.email.lower() for e in lead_priv.all_emails}
        for blocked in ("privacy@acme-electric.com", "pir@acme-electric.com", "ir@acme-electric.com", "legal@acme-electric.com", "person@acme-electric.com", "alexmartinez.com@gmail.com", "facilities@state.edu"):
            self.assertNotIn(blocked, found_ems, f"{blocked} should be excluded")
        self.assertIn("estimating@acme-electric.com", found_ems)
        self.assertIn("sales@acme-electric.com", found_ems)
        self.assertIn("office@acme-electric.com", found_ems)

        html_listicle = """
        <html><title>Top 5 Commercial Electrical Contractors in Houston</title><body>
          <p>Review of Top 5 Electrical Contractors</p>
          <a href="mailto:editor@listicleblog.com">editor@listicleblog.com</a>
        </body></html>
        """
        self.assertIsNone(
            scraper.parse_html_content(html_listicle, "https://contractorpicks.com/blog/top-5-electrical", country="United States", city="Houston", niche="Electrical")
        )

        # 2. LinkedIn person-vs-company resolution never leaks person's name into company_name
        agent = SearchDiscoveryAgent(serper_api_key="test_k", query_mode="auto")

        async def _li_check():
            with patch.object(agent, "query_serper_search", return_value=[]):
                li_corp = await scraper._scrape_linkedin_candidate(
                    url="https://www.linkedin.com/in/alex-martinez-123",
                    discovery_agent=agent,
                    country="United States",
                    city="Houston",
                    niche="Commercial Construction",
                    known_metadata={"title": "Alex Martinez - Estimator | LinkedIn", "snippet": "Reach me at alex@apexmechanical.com"},
                )
                li_webmail = await scraper._scrape_linkedin_candidate(
                    url="https://www.linkedin.com/in/alex-martinez-456",
                    discovery_agent=agent,
                    country="United States",
                    city="Houston",
                    niche="Commercial Construction",
                    known_metadata={"title": "Alex Martinez - Commercial Construction Consultant - LinkedIn", "snippet": "Contact alex.martinez@gmail.com"},
                )
                return li_corp, li_webmail

        li_corp, li_webmail = asyncio.run(_li_check())
        self.assertIsNotNone(li_corp)
        self.assertNotIn("alex martinez", li_corp.company_name.lower())
        self.assertIn("apex", li_corp.company_name.lower())
        self.assertIsNotNone(li_webmail)
        self.assertNotIn("alex martinez", li_webmail.company_name.lower())

        # 3. Bluebook exact yield (36/36) for Operator when directory listings yield only 7 & trade fallback kicks in
        tag = uuid.uuid4().hex[:6]
        op_id = f"op_bb36_{tag}"
        op_user = f"opbb36_{tag}"

        class _Resp:
            def __init__(self, url, code, html):
                self.url = url
                self.status_code = code
                self.text = html
                self.headers = {"content-type": "text/html"}

        async def _fake_get_bb36(client_self, url, *args, **kwargs):
            u = str(url).lower()
            if "thebluebook.com" in u:
                return _Resp(url, 403, "<html><title>403</title></html>")
            p = urlparse(str(url))
            dom = p.netloc.replace("www.", "")
            return _Resp(url, 200, f"<html><title>Terms of Service</title><body><a href='mailto:bids@{dom}'>bids@{dom}</a><a href='mailto:privacy@{dom}'>privacy@{dom}</a></body></html>")

        async def _fake_search_bb36(search_self, query, country, page, client, num=20, is_cancelled=None):
            ql = query.lower()
            if "official website" in ql or "email contact" in ql:
                digs = [w for w in ql.split() if w.isdigit()]
                if digs:
                    n = int(digs[0])
                    dom = f"bb36-{tag}-{n:03d}.com"
                    return [{"link": f"https://{dom}", "title": f"Trade Co {n}", "snippet": f"estimating@{dom}"}]
                return []
            if "thebluebook" in ql:
                if page == 1 and "houston" in ql:
                    return [{"link": f"https://www.thebluebook.com/iProView/{80000+i}", "title": f"Trade Co {i} | The Blue Book", "snippet": ""} for i in range(1, 8)]
                return []
            # Trade-specific fallback web discovery supplies remaining contractor sites
            start = (page - 1) * 10 + 10
            return [{"link": f"https://bb36-{tag}-{i:03d}.com", "title": f"Trade Co {i}", "snippet": ""} for i in range(start, start + 10)]

        jid36 = f"bb36_{tag}"

        async def _run_bb36():
            with patch.object(SearchDiscoveryAgent, "check_api_key", return_value="test_k"), \
                 patch.object(SearchDiscoveryAgent, "query_serper_places", return_value=[]), \
                 patch.object(SearchDiscoveryAgent, "query_serper_search", new=_fake_search_bb36), \
                 patch("httpx.AsyncClient.get", new=_fake_get_bb36), \
                 patch("api.routes.verify_mx_record", return_value={"has_mx": True, "deliverable": True}), \
                 patch("core.hygiene.zero_bounce_shield.ZeroBounceHygieneShield.verify_stage_2_mx", return_value=(True, ["mx.test.com"], "OK")), \
                 patch("core.hygiene.zero_bounce_shield.ZeroBounceHygieneShield.verify_stage_3_smtp_ping", return_value=(None, None, "Blocked")):
                _register_job(jid36, op_id)
                req36 = ScrapeRequest(max_results=36, workspace_mode="bluebook", country="United States", state="Texas", city="Houston", region="North America", niche="Electrical Contractor")
                await _run_scrape_job(jid36, req36, op_id=op_id, owner_username=op_user, tenant_id=op_id)
                return _scrape_jobs[jid36]["result"]

        try:
            res36 = asyncio.run(_run_bb36())
            self.assertEqual(res36["verified_count"], 36)
            for item in res36["verified_leads"]:
                self.assertEqual(item.get("workspace_mode"), "bluebook")
                self.assertNotIn("privacy@", item.get("primary_email", ""))
                self.assertNotEqual(item.get("company_name"), "Terms of Service")
        finally:
            _scrape_jobs.pop(jid36, None)
            with self.db.get_connection() as conn:
                for tbl in ("outreach_queue", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id = ?", (op_id,))
                conn.execute("DELETE FROM dedup_registry WHERE owner_username = ?", (op_user,))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("outreach", "leads"):
                    self.mongo.db[coll].delete_many({"operator_id": op_id})
                self.mongo.db["scrape_jobs"].delete_many({"job_id": jid36})

    def test_17_dispatch_single_send_lock_timeout_rollback_and_zero_sqlite_file(self):
        """
        Verifies:
        1. Zero nexus_vault.db SQLite file exists on disk.
        2. TimeoutError on dispatch keeps lead retryable without false increment.
        3. Retry dispatch succeeds once (+1 increment), and duplicate dispatch is idempotently blocked.
        """
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        # 1. Zero SQLite file on disk
        self.assertFalse((PROJECT_ROOT / "database" / "nexus_vault.db").exists())

        from auth.user_manager import get_user_manager
        um = get_user_manager()
        op_res = um.create_operator_account(
            username=f"op_lock_{self.tag}",
            password="StrongPassword!99",
            full_name="Lock Test Operator",
            email=f"oplock_{self.tag}@company.com",
            daily_scrape_quota=100,
            daily_send_quota=50,
        )
        op_id = op_res["user_id"]
        op_user = f"op_lock_{self.tag}"
        op_tok = create_access_token(op_id, op_user, "operator", "Lock Test Operator")
        op_headers = {"Authorization": f"Bearer {op_tok}"}

        try:
            mb = self.rotator.enroll_mailbox(
                email_address=f"sender_{self.tag}@lock-test.io",
                display_name="H.Huddair Team",
                daily_limit=45,
                operator_id=op_id,
                owner_username=op_user,
                smtp_host="mail.lock-test.io",
                smtp_port=587,
                smtp_username=f"sender_{self.tag}@lock-test.io",
                smtp_password="SecretPassword!1",
                provider="custom_smtp",
            )
            q_res = self.gate.queue_outreach(
                lead_id=f"lead_lock_{self.tag}",
                company_name="Contact Apex Builders",
                recipient=f"prospect_{self.tag}@clientcorp.com",
                country="United States",
                niche="Commercial Construction",
                operator_id=op_id,
                owner_username=op_user,
                tenant_id=op_id,
                phone_number="%2B61412345678",
            )
            q_id = q_res["queue_id"]
            self.assertEqual(q_res["company_name"], "Apex Builders")

            # Approve first
            self.gate.approve_outreach_item(q_id, approver=op_user, operator_id=op_id, owner_username=op_user, tenant_id=op_id)

            # Simulate TimeoutError during SMTP dispatch: must roll back cleanly, 0 sent, retryable
            with patch("smtplib.SMTP", side_effect=TimeoutError("timed out")):
                with patch("smtplib.SMTP_SSL", side_effect=TimeoutError("timed out")):
                    fail_res = self.client.post(
                        "/api/outreach/dispatch-now",
                        headers=op_headers,
                        json={"bypass_window": True, "queue_id": q_id},
                    )
                    self.assertEqual(fail_res.status_code, 400)

            prof_after_fail = um.get_user_profile(op_id)
            self.assertEqual(prof_after_fail["daily_sends_today"], 0)
            mbs_after_fail = self.rotator.get_all_mailboxes_status(operator_id=op_id, owner_username=op_user)
            self.assertEqual(mbs_after_fail[0]["sent_today"], 0)
            q_doc = self.mongo.db.outreach.find_one({"id": q_id})
            self.assertEqual(q_doc["status"], "APPROVED")
            self.assertTrue(q_doc.get("retryable"))

            # Concurrent retry: 1 send succeeds (+1 increment), duplicate blocked cleanly
            with patch("smtplib.SMTP") as mock_smtp:
                inst = mock_smtp.return_value
                inst.sendmail.return_value = {}
                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(self.gate.dispatch_approved_outreach, q_id, op_id, True, op_user, op_id)
                    f2 = pool.submit(self.gate.dispatch_approved_outreach, q_id, op_id, True, op_user, op_id)
                    r1, r2 = f1.result(), f2.result()
                success_count = sum(1 for r in (r1, r2) if r.get("success"))
                self.assertEqual(success_count, 1)
                self.assertEqual(inst.sendmail.call_count, 1)

            prof_after_ok = um.get_user_profile(op_id)
            self.assertEqual(prof_after_ok["daily_sends_today"], 1)
            mbs_after_ok = self.rotator.get_all_mailboxes_status(operator_id=op_id, owner_username=op_user)
            self.assertEqual(mbs_after_ok[0]["sent_today"], 1)
        finally:
            um.delete_operator_account(op_id)
            with self.db.get_connection() as conn:
                for tbl in ("outreach_queue", "mailbox_rotator", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id = ?", (op_id,))
                conn.execute("DELETE FROM followup_sequences WHERE recipient_email LIKE ?", (f"%{self.tag}%",))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("outreach", "leads", "mailboxes", "users", "logs"):
                    self.mongo.db[coll].delete_many({"$or": [{"operator_id": op_id}, {"id": op_id}]})

    def test_18_m365_custom_smtp_fallback_honest_health_and_e2e_lifecycle(self):
        """
        Verifies:
        1. Zero-config Custom SMTP & M365 strip any webhook_url and auto-configure HTTPS 443 (M365) / Auto-Port (Custom).
        2. Custom SMTP auto-probes ports (465 SSL / 587 / 2525 / 25 & IMAP 993 / 143 STARTTLS) and separates PORT_BLOCKED vs AUTH_FAILED without webhook fallback.
        3. Microsoft 365 dispatches and syncs replies purely over HTTPS Port 443 (Graph API / EWS) -> Hot Lead -> AI Response -> Converted for both Admin & Operator.
        4. Connection failure / missing DNS never reports misleading HEALTHY badge.
        """
        from core.outreach.inbox_rotator import build_smtp_transport_candidates, build_imap_transport_candidates, classify_mail_error

        admin_tok = create_access_token(f"adm_m365_{self.tag}", f"admm365_{self.tag}", "admin", "H.Huddair")
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}

        # 0. Verify Custom SMTP multi-port/security candidates & error classification
        c_smtp = build_smtp_transport_candidates(f"Jason_{self.tag}@professionalestimate.com", provider="custom_smtp")
        self.assertTrue(any(p == 465 and sec == "ssl" for _, p, sec in c_smtp))
        self.assertTrue(any(p == 587 and sec == "starttls" for _, p, sec in c_smtp))
        self.assertTrue(any(p == 2525 for _, p, _ in c_smtp))
        self.assertTrue(any(p == 25 for _, p, _ in c_smtp))
        c_imap = build_imap_transport_candidates(f"Jason_{self.tag}@professionalestimate.com", provider="custom_smtp")
        self.assertTrue(any(p == 993 and sec == "ssl" for _, p, sec in c_imap))
        self.assertTrue(any(p == 143 and sec == "starttls" for _, p, sec in c_imap))
        self.assertEqual(classify_mail_error(TimeoutError("timed out"), "mail.example.com", 465)[0], "PORT_BLOCKED")
        self.assertEqual(classify_mail_error(Exception("535 5.7.8 Authentication failed"), "mail.example.com", 587)[0], "AUTH_FAILED")

        # 1. Zero-config Custom SMTP (Email + Password only, without HTTPS bridge webhook)
        r_cust = self.client.post(
            "/api/mailboxes",
            headers=admin_hdrs,
            json={
                "email_address": f"Jason_{self.tag}@professionalestimate.com",
                "display_name": "Jason",
                "provider": "custom_smtp",
                "smtp_password": "Pro1123!?",
            },
        )
        self.assertEqual(r_cust.status_code, 200, r_cust.text)
        cust_mb = r_cust.json()
        self.assertEqual(cust_mb["provider"], "custom_smtp")
        self.assertEqual(cust_mb["webhook_url"], "")
        self.assertTrue(cust_mb["smtp_host"].startswith(("mail.", "smtp.")))
        self.assertNotEqual(cust_mb["health_state"], "HEALTHY")

        # Custom SMTP /test distinguishes PORT_BLOCKED cleanly when no HTTPS bridge is configured
        with patch("imaplib.IMAP4_SSL", side_effect=TimeoutError("timed out")), \
             patch("imaplib.IMAP4", side_effect=TimeoutError("timed out")), \
             patch("smtplib.SMTP_SSL", side_effect=TimeoutError("timed out")), \
             patch("smtplib.SMTP", side_effect=TimeoutError("timed out")):
            tc_resp = self.client.post(f"/api/mailboxes/{cust_mb['id']}/test", headers=admin_hdrs)
            self.assertEqual(tc_resp.status_code, 200)
            tc_data = tc_resp.json()
            self.assertFalse(tc_data["success"])
            self.assertEqual(tc_data["error_category"], "PORT_BLOCKED")
            self.assertIn("blocked", tc_data["smtp"]["detail"].lower())

        # 2. M365 mailbox defaults to HTTPS Port 443 and reports honest failure when Graph/EWS fails
        r_m365 = self.client.post(
            "/api/mailboxes",
            headers=admin_hdrs,
            json={
                "email_address": f"m365_{self.tag}@contoso-client.com",
                "display_name": "M365 Sender",
                "provider": "microsoft365",
                "smtp_password": "M365Password!",
            },
        )
        self.assertEqual(r_m365.status_code, 200, r_m365.text)
        m365_mb = r_m365.json()
        self.assertEqual(m365_mb["smtp_host"], "graph.microsoft.com")
        self.assertEqual(m365_mb["smtp_port"], 443)
        self.assertEqual(m365_mb["imap_host"], "graph.microsoft.com")
        self.assertEqual(m365_mb["imap_port"], 443)
        self.assertEqual(m365_mb["webhook_url"], "")

        with patch("core.outreach.m365_graph.test_m365_https_connection", return_value={
                 "ok": False, "host": "graph.microsoft.com", "port": 443,
                 "transport": "M365_GRAPH_443", "error_category": "MFA_REQUIRED",
                 "detail": "Microsoft 365 requires MFA.",
             }), \
             patch("imaplib.IMAP4_SSL", side_effect=Exception("[AUTHENTICATIONFAILED] Basic authentication is disabled")), \
             patch("smtplib.SMTP", side_effect=Exception("535 5.7.139 Authentication unsuccessful")), \
             patch("core.outreach.mx_verifier.check_sender_dns_health", return_value={
                 "domain": "contoso-client.com", "spf": True, "dkim": False, "dmarc": False,
                 "score": 40, "grade": "C", "status": "DNS_WARNING", "critical_missing": True,
                 "warnings": ["DMARC record missing on _dmarc.contoso-client.com"], "details": [],
             }):
            t_resp = self.client.post(f"/api/mailboxes/{m365_mb['id']}/test", headers=admin_hdrs)
            self.assertEqual(t_resp.status_code, 200)
            t_data = t_resp.json()
            self.assertFalse(t_data["success"])
            self.assertEqual(t_data["health_state"], "ACTION_REQUIRED")
            self.assertIn(t_data["error_category"], ("MFA_REQUIRED", "AUTH_FAILED"))
            self.assertTrue(t_data["dns_health"]["critical_missing"])

        try:
            q_m = self.gate.queue_outreach(
                lead_id=f"lead_m365_{self.tag}",
                company_name="Contact Summit Contractors",
                recipient=f"buyer_{self.tag}@summitbuild.com",
                country="United States",
                niche="Commercial Construction",
                operator_id=f"adm_m365_{self.tag}",
                owner_username=f"admm365_{self.tag}",
                tenant_id=f"adm_m365_{self.tag}",
            )
            qid = q_m["queue_id"]
            with self.db.get_connection() as conn:
                conn.execute("UPDATE outreach_queue SET mailbox_used = ?, status = 'APPROVED' WHERE id = ?", (m365_mb["email_address"], qid))
                conn.commit()
            self.mongo.db.outreach.update_one({"id": qid}, {"$set": {"mailbox_used": m365_mb["email_address"], "status": "APPROVED"}})

            # 3. Dispatch over Microsoft Graph HTTPS 443 (zero SMTP, zero Webhook call)
            with patch("core.outreach.approval_gate._send_webhook_request") as mock_wh, \
                 patch("core.outreach.m365_graph.send_m365_https_mail", return_value={
                     "ok": True,
                     "transport": "M365_GRAPH_443",
                     "message_id": f"<graph-out-{self.tag}@contoso-client.com>",
                     "detail": "Dispatched via Microsoft Graph API HTTPS 443",
                 }) as mock_graph_send:
                disp = self.gate.dispatch_approved_outreach(
                    qid,
                    operator_id=f"adm_m365_{self.tag}",
                    bypass_window=True,
                    owner_username=f"admm365_{self.tag}",
                    tenant_id=f"adm_m365_{self.tag}",
                )
                self.assertTrue(disp.get("success"), f"Expected M365 Graph 443 dispatch success: {disp}")
                self.assertEqual(disp.get("delivery_method"), "M365_GRAPH_443")
                self.assertTrue(mock_graph_send.called)
                self.assertFalse(mock_wh.called)

            # 4. Poll replies via M365 Graph HTTPS 443 -> advances lead to Hot Lead -> 1-Click AI Reply over Graph 443 -> Converted
            with patch("core.outreach.m365_graph.fetch_m365_https_replies", return_value={
                "ok": True,
                "transport": "M365_GRAPH_443",
                "messages": [{
                    "sender_email": f"buyer_{self.tag}@summitbuild.com",
                    "subject": "Re: Quick question",
                    "body": "Sounds good, send details",
                    "message_id": f"<reply-graph-{self.tag}@summitbuild.com>",
                    "in_reply_to": f"<graph-out-{self.tag}@contoso-client.com>",
                    "references": "",
                    "received_at": "2026-12-12T10:00:00Z",
                }],
            }):
                poll_res = self.listener.poll_enrolled_inboxes(
                    operator_id=f"adm_m365_{self.tag}",
                    owner_username=f"admm365_{self.tag}",
                    is_admin=True,
                    tenant_id=f"adm_m365_{self.tag}",
                )
                self.assertGreaterEqual(poll_res.get("new_replies_count", 0), 1, poll_res)

            hot_leads = self.client.get("/api/outreach/hot-leads", headers=admin_hdrs).json()
            matched_hl = next((h for h in hot_leads if h.get("sender_email") == f"buyer_{self.tag}@summitbuild.com"), None)
            self.assertIsNotNone(matched_hl)
            self.assertNotIn("Contact ", matched_hl.get("ai_suggested_reply", ""))

            with patch("core.outreach.approval_gate._send_webhook_request") as mock_hr_wh, \
                 patch("core.outreach.m365_graph.send_m365_https_mail", return_value={
                     "ok": True,
                     "transport": "M365_GRAPH_443",
                     "message_id": f"<graph-hr-{self.tag}@contoso-client.com>",
                     "detail": "Dispatched via Microsoft Graph API HTTPS 443",
                 }) as mock_hr_graph:
                hr = self.client.post(
                    "/api/outreach/send-hot-reply",
                    headers=admin_hdrs,
                    json={
                        "reply_id": matched_hl["id"],
                        "recipient": f"buyer_{self.tag}@summitbuild.com",
                        "response_body": matched_hl["ai_suggested_reply"],
                    },
                )
                self.assertEqual(hr.status_code, 200, hr.text)
                self.assertEqual(hr.json()["stage"], "Converted")
                self.assertEqual(hr.json()["dispatched_via"], "M365_GRAPH_443")
                self.assertTrue(mock_hr_graph.called)
                self.assertFalse(mock_hr_wh.called)

            # 5. Operator-level parity check: Operator can enroll M365 (Port 443 HTTPS) & Custom SMTP with zero webhooks
            op_m365_tok = create_access_token(f"op_m365_{self.tag}", f"opm365_{self.tag}", "operator", "Op M365")
            op_m365_hdrs = {"Authorization": f"Bearer {op_m365_tok}"}
            from auth.user_manager import get_user_manager
            op_created = get_user_manager().create_operator_account(
                username=f"opm365_{self.tag}",
                password="StrongPassword!99",
                full_name="Op M365",
                email=f"opm365_{self.tag}@contoso-client.com",
            )
            op_uid = op_created["user_id"]
            op_m365_tok = create_access_token(op_uid, f"opm365_{self.tag}", "operator", "Op M365")
            op_m365_hdrs = {"Authorization": f"Bearer {op_m365_tok}"}
            try:
                r_op_m = self.client.post(
                    "/api/mailboxes",
                    headers=op_m365_hdrs,
                    json={
                        "email_address": f"opm365_{self.tag}@contoso-client.com",
                        "display_name": "Op M365",
                        "provider": "microsoft365",
                        "smtp_password": "OpM365Password!",
                    },
                )
                self.assertEqual(r_op_m.status_code, 200, r_op_m.text)
                self.assertEqual(r_op_m.json()["smtp_port"], 443)
                self.assertEqual(r_op_m.json()["webhook_url"], "")
            finally:
                get_user_manager().delete_operator_account(op_uid)
                if self.mongo and self.mongo.db is not None:
                    self.mongo.db.users.delete_many({"id": op_uid})
                    self.mongo.db.mailboxes.delete_many({"operator_id": op_uid})
        finally:
            with self.db.get_connection() as conn:
                for tbl in ("outreach_queue", "mailbox_rotator", "inbox_replies", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id = ?", (f"adm_m365_{self.tag}",))
                conn.execute("DELETE FROM followup_sequences WHERE recipient_email LIKE ?", (f"%{self.tag}%",))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("outreach", "leads", "mailboxes", "inbox_replies", "logs"):
                    self.mongo.db[coll].delete_many({"operator_id": f"adm_m365_{self.tag}"})

    def test_19_unified_quotas_contact_strip_phone_decode_and_directory_filters(self):
        """
        Verifies unified global quotas across modes, 'Contact ' prefix removal,
        %2B phone decoding, slogan/directory filtering (BuildZoom/BlockRenovation/govdelivery),
        and personal LinkedIn filtering when company leads are expected.
        """
        from core.agents.scraper_agent import SearchDiscoveryAgent, DeepScraperAgent, _dedupe_phones
        from core.hygiene.lead_validator import LeadValidationFilter

        # 1. Phone decode
        self.assertEqual(_dedupe_phones(["%2B61412345678", "tel:%2B61412345678"]), ["+61412345678"])

        # 2. Contact prefix & slogan cleanup
        self.assertEqual(LeadValidationFilter.clean_company_name("Contact Apex Roofing LLC", "apexroofing.com"), "Apex Roofing LLC")
        self.assertEqual(
            LeadValidationFilter.clean_company_name("Your Trusted Partner For Commercial Roofing Since 1995", "summitbuild.com"),
            "Summitbuild",
        )

        # 3. Directories & govdelivery filtered, real sites kept
        self.assertIsNone(SearchDiscoveryAgent.clean_candidate_url("https://www.buildzoom.com/contractor/abc"))
        self.assertIsNone(SearchDiscoveryAgent.clean_candidate_url("https://www.blockrenovation.com/pros/xyz"))
        self.assertIsNone(SearchDiscoveryAgent.clean_candidate_url("https://public.govdelivery.com/accounts/tx"))
        self.assertIsNotNone(SearchDiscoveryAgent.clean_candidate_url("https://www.summitbuild.com/contact"))

        # 4. LinkedIn personal /in/ rejected when target_type == 'company', /company/ kept
        self.assertIsNone(
            SearchDiscoveryAgent.clean_candidate_url("https://www.linkedin.com/in/john-doe-99", workspace_mode="linkedin", linkedin_target_type="company")
        )
        self.assertIsNotNone(
            SearchDiscoveryAgent.clean_candidate_url("https://www.linkedin.com/company/summit-builders", workspace_mode="linkedin", linkedin_target_type="company")
        )
        self.assertIsNotNone(
            SearchDiscoveryAgent.clean_candidate_url("https://www.linkedin.com/in/john-doe-99", workspace_mode="linkedin", linkedin_target_type="people")
        )

        # 5. Unified quota shared across google, bluebook, and linkedin
        from auth.user_manager import get_user_manager
        um = get_user_manager()
        op_res = um.create_operator_account(
            username=f"op_uq_{self.tag}",
            password="StrongPassword!99",
            full_name="Unified Quota Op",
            email=f"opuq_{self.tag}@company.com",
            daily_scrape_quota=5,
            daily_send_quota=2,
            bluebook_access=True,
            linkedin_access=True,
        )
        op_id = op_res["user_id"]
        op_tok = create_access_token(op_id, f"op_uq_{self.tag}", "operator", "Unified Quota Op")
        op_hdrs = {"Authorization": f"Bearer {op_tok}"}
        try:
            um.check_and_consume_quota(op_id, "scrape", 3, consume=True)
            an_resp = self.client.get("/api/analytics/deliverability?workspace_mode=bluebook", headers=op_hdrs)
            self.assertEqual(an_resp.status_code, 200)
            an_data = an_resp.json()
            self.assertEqual(an_data["global_daily_scrape_used"], 3)
            self.assertEqual(an_data["global_daily_scrape_limit"], 5)

            um.check_and_consume_quota(op_id, "scrape", 2, consume=True)
            with self.assertRaises(PermissionError):
                um.check_and_consume_quota(op_id, "scrape", 1, consume=False)
        finally:
            um.delete_operator_account(op_id)
            if self.mongo and self.mongo.db is not None:
                self.mongo.db.users.delete_many({"id": op_id})

    def test_20_m365_https_proxy_consumers_device_code_and_db_init(self):
        """
        Verifies:
        1. Reverse proxy X-Forwarded-Proto produces https:// redirect_uri on Render.
        2. @outlook.com defaults to /consumers while custom domains default to /common.
        3. Device Code flow persists state & tokens purely in MongoDB across Admin & Operator.
        4. Database init label works when db_path is ':memory:' str without "'str' object has no attribute 'name'".
        """
        from core.outreach.m365_graph import resolve_m365_tenant
        self.assertEqual(resolve_m365_tenant(None, "nexus.outreach@outlook.com"), "consumers")
        self.assertEqual(resolve_m365_tenant(None, "sales@company.com"), "common")
        self.assertEqual(resolve_m365_tenant({"oauth_tenant_id": "custom-tid"}, "nexus.outreach@outlook.com"), "custom-tid")

        # Database init label check (:memory: str)
        db_label = getattr(self.db.db_path, "name", None) or str(self.db.db_path)
        self.assertTrue(bool(db_label))

        admin_tok = create_access_token(f"adm_dc_{self.tag}", f"admdc_{self.tag}", "admin", "H.Huddair")
        admin_hdrs = {"Authorization": f"Bearer {admin_tok}"}

        r_mb = self.client.post(
            "/api/mailboxes",
            headers=admin_hdrs,
            json={
                "email_address": f"dc_{self.tag}@outlook.com",
                "display_name": "Outlook Sender",
                "provider": "microsoft365",
                "smtp_password": "TempPassword!1",
                "oauth_client_id": "custom-client-123",
            },
        )
        self.assertEqual(r_mb.status_code, 200, r_mb.text)
        mb_id = r_mb.json()["id"]

        try:
            # 1. X-Forwarded-Proto -> https:// + consumers tenant for @outlook.com
            st_resp = self.client.get(
                f"/api/mailboxes/m365/oauth/start/{mb_id}",
                headers={
                    **admin_hdrs,
                    "x-forwarded-proto": "https",
                    "x-forwarded-host": "nexus-pulse-71dp.onrender.com",
                },
            )
            self.assertEqual(st_resp.status_code, 200, st_resp.text)
            st_data = st_resp.json()
            self.assertEqual(st_data["redirect_uri"], "https://nexus-pulse-71dp.onrender.com/api/mailboxes/m365/oauth/callback")
            self.assertIn("/consumers/oauth2/v2.0/authorize", st_data["authorize_url"])
            self.assertIn("client_id=custom-client-123", st_data["authorize_url"])

            # 2. Device Code start & poll persistence in MongoDB
            with patch("core.outreach.m365_graph.start_m365_device_code", return_value={
                "ok": True,
                "device_code": f"devcode_{self.tag}",
                "user_code": "ABCD-1234",
                "verification_uri": "https://microsoft.com/devicelogin",
                "expires_in": 900,
                "interval": 5,
                "message": "Enter ABCD-1234",
                "tenant_id": "consumers",
                "client_id": "custom-client-123",
            }):
                dc_start = self.client.post(f"/api/mailboxes/m365/device-code/start/{mb_id}", headers=admin_hdrs, json={})
                self.assertEqual(dc_start.status_code, 200, dc_start.text)
                flow_id = dc_start.json()["flow_id"]
                self.assertEqual(dc_start.json()["user_code"], "ABCD-1234")

            with patch("core.outreach.m365_graph.poll_m365_device_code", return_value={
                "ok": False, "status": "PENDING", "detail": "Waiting..."
            }):
                dc_p1 = self.client.post(f"/api/mailboxes/m365/device-code/poll/{mb_id}", headers=admin_hdrs, json={"flow_id": flow_id})
                self.assertEqual(dc_p1.status_code, 200)
                self.assertFalse(dc_p1.json()["success"])
                self.assertEqual(dc_p1.json()["status"], "PENDING")

            with patch("core.outreach.m365_graph.poll_m365_device_code", return_value={
                "ok": True,
                "status": "CONNECTED",
                "oauth_access_token": f"acc_tok_{self.tag}",
                "oauth_refresh_token": f"ref_tok_{self.tag}",
                "oauth_expires_at": "2099-01-01T00:00:00+00:00",
                "oauth_tenant_id": "consumers",
                "oauth_client_id": "custom-client-123",
                "m365_auth_mode": "GRAPH_OAUTH",
            }):
                dc_p2 = self.client.post(f"/api/mailboxes/m365/device-code/poll/{mb_id}", headers=admin_hdrs, json={"flow_id": flow_id})
                self.assertEqual(dc_p2.status_code, 200)
                self.assertTrue(dc_p2.json()["success"])
                self.assertEqual(dc_p2.json()["status"], "CONNECTED")

            mb_doc = self.mongo.db.mailboxes.find_one({"$or": [{"id": mb_id}, {"mailbox_id": mb_id}]})
            self.assertEqual(mb_doc["oauth_access_token"], f"acc_tok_{self.tag}")
            self.assertEqual(mb_doc["health_state"], "HEALTHY")
            self.assertEqual(mb_doc["webhook_url"], "")
        finally:
            if self.mongo and self.mongo.db is not None:
                for coll in ("mailboxes", "m365_oauth_states", "logs"):
                    self.mongo.db[coll].delete_many({"$or": [{"id": mb_id}, {"mailbox_id": mb_id}, {"operator_id": f"adm_dc_{self.tag}"}]})

    def test_21_gmail_deliverability_zero_config_m365_no_zoho_fallback(self):
        """
        Verifies Phase 2 fixes across Admin & Operator:
        1. Gmail default template + closing use conversational 1:1 plain text without 'reply STOP' bulk spam signature.
        2. Webmail recipient domain (@gmail.com) never synthesizes https://gmail.com website_url.
        3. Gmail IMAP strictly uses 993 SSL; M365 & Custom SMTP never fall back blindly to mail.outlook.com:465 or imap.zoho.com:993.
        4. Missing M365_CLIENT_ID never triggers Microsoft first-party invalid_request consent error.
        """
        from core.outreach.inbox_rotator import build_imap_transport_candidates, build_smtp_transport_candidates
        from core.outreach.m365_graph import start_m365_device_code

        # 1. Gmail & M365 & Custom transport candidates
        g_imap = build_imap_transport_candidates("huddairjutt7@gmail.com", provider="google", primary_host="imap.gmail.com", primary_port=993)
        self.assertEqual(g_imap, [("imap.gmail.com", 993, "ssl")])

        m_smtp = build_smtp_transport_candidates("nexus.outreach@outlook.com", provider="microsoft365")
        self.assertEqual(m_smtp[0], ("smtp-mail.outlook.com", 587, "starttls"))
        self.assertFalse(any(h == "mail.outlook.com" for h, _, _ in m_smtp))

        m_imap = build_imap_transport_candidates("nexus.outreach@outlook.com", provider="microsoft365")
        self.assertEqual(m_imap[0], ("outlook.office365.com", 993, "ssl"))
        self.assertFalse(any("zoho.com" in h for h, _, _ in m_imap))

        cust_imap = build_imap_transport_candidates("hello@unhosteddomain.example", provider="custom_smtp")
        self.assertFalse(any("zoho.com" in h for h, _, _ in cust_imap))
        cust_smtp = build_smtp_transport_candidates("hello@unhosteddomain.example", provider="custom_smtp")
        self.assertFalse(any("zoho.com" in h for h, _, _ in cust_smtp))

        # 2. M365 missing M365_CLIENT_ID handled cleanly without first-party GUID error
        with patch.dict(os.environ, {"M365_CLIENT_ID": ""}):
            dc_res = start_m365_device_code({"email_address": "nexus.outreach@outlook.com"})
            self.assertFalse(dc_res["ok"])
            self.assertEqual(dc_res["error_category"], "OAUTH_APP_CONFIG")
            self.assertNotIn("d3590ed6", str(dc_res))

        # 3. Default template & queue_outreach avoid https://gmail.com & 'reply STOP'
        rendered = self.tpl_mgr.match_and_render_template(
            operator_id=f"nop_{self.tag}", niche="Roofing", company_name="Summit Roofing", recipient_email="sajjad@gmail.com", country="US"
        )
        self.assertNotIn("reply 'stop'", rendered["body"].lower())
        q_item = self.gate.queue_outreach(
            lead_id=f"lead_wm_{self.tag}",
            company_name="Summit Roofing",
            recipient="sajjad@gmail.com",
            country="United States",
            niche="Roofing",
            operator_id=f"nop_{self.tag}",
            owner_username=f"nop_{self.tag}",
            tenant_id=f"nop_{self.tag}",
        )
        try:
            q_doc = self.mongo.db.outreach.find_one({"id": q_item["queue_id"]})
            self.assertEqual(q_doc.get("website_url", ""), "")
        finally:
            if self.mongo and self.mongo.db is not None:
                self.mongo.db.outreach.delete_many({"operator_id": f"nop_{self.tag}"})

    def test_22_deliverability_stop_sanitization_public_url_and_orphan_cleanup(self):
        """
        Verifies Phase 1/Mode 1 live web observations are fixed:
        1. analyze_spam_triggers flags legacy STOP/template spam signatures; sanitize_content neutralizes them + Re: prefixes.
        2. Dispatching a legacy template over Webhook strips STOP boilerplate and includes non-empty message_id.
        3. Public webmail website_url (https://gmail.com) is stripped in queue_outreach, /outreach/pending, and /kanban/leads.
        4. Deleting queue items or hot-lead replies cascades to inbox_replies and orphaned leads cleanly.
        """
        from core.outreach.reply_listener import get_reply_listener

        # 1. Spam analyzer & sanitizer
        legacy_subj = "Re: Commercial Estimation & Tenders - Acme Builders"
        legacy_body = "Hi team,\nWe help with takeoffs.\n\n---\nIf you prefer not to receive future emails, please reply 'STOP' to opt out."
        trig = self.tpl_mgr.analyze_spam_triggers(legacy_subj, legacy_body)
        self.assertFalse(trig["is_safe"])
        self.assertLess(trig["score"], 100)
        san = self.tpl_mgr.sanitize_content(legacy_subj, legacy_body)
        self.assertFalse(san["subject"].lower().startswith("re:"))
        self.assertNotIn("reply 'stop'", san["body"].lower())
        self.assertIn("prefer I not follow up", san["body"])

        # 2. Setup Admin operator + mailbox + queue item with explicit https://gmail.com + legacy STOP body
        adm_id = f"adm_obs_{self.tag}"
        adm_user = f"admob_{self.tag}"
        adm_tok = create_access_token(adm_id, adm_user, "admin", "Obs Admin")
        adm_hdrs = {"Authorization": f"Bearer {adm_tok}"}

        mb = self.rotator.enroll_mailbox(
            email_address=f"obs_{self.tag}@gmail.com",
            display_name="Huddair Sajjad",
            daily_limit=45,
            operator_id=adm_id,
            owner_username=adm_user,
            tenant_id=adm_id,
            provider="google",
            smtp_password="app-pass-16chars",
            webhook_url="https://script.google.com/macros/s/obs_test/exec",
        )
        lead_id = f"gmail.com_prospect_{self.tag}@gmail.com"
        self.mongo.insert_lead({
            "lead_id": lead_id,
            "domain": "gmail.com",
            "website_url": "https://gmail.com",
            "primary_email": f"prospect_{self.tag}@gmail.com",
            "company_name": "Obs Builders",
            "workspace_mode": "google",
            "operator_id": adm_id,
            "owner_username": adm_user,
            "tenant_id": adm_id,
        })
        q = self.gate.queue_outreach(
            lead_id=lead_id,
            company_name="Obs Builders",
            recipient=f"prospect_{self.tag}@gmail.com",
            country="United States",
            niche="Roofing",
            custom_subject=legacy_subj,
            custom_body=legacy_body,
            operator_id=adm_id,
            owner_username=adm_user,
            tenant_id=adm_id,
            website_url="https://gmail.com",
        )
        qid = q["queue_id"]
        try:
            # Verify /outreach/pending & /kanban/leads strip https://gmail.com -> ""
            pend_r = self.client.get("/api/outreach/pending?workspace_mode=google", headers=adm_hdrs)
            self.assertEqual(pend_r.status_code, 200)
            p_match = next((x for x in pend_r.json() if x.get("queue_id") == qid), None)
            self.assertIsNotNone(p_match)
            self.assertEqual(p_match.get("website_url", ""), "")

            kb_r = self.client.get("/api/kanban/leads?workspace_mode=google", headers=adm_hdrs)
            self.assertEqual(kb_r.status_code, 200)
            k_match = next((x for x in kb_r.json() if x.get("queue_id") == qid), None)
            self.assertIsNotNone(k_match)
            self.assertEqual(k_match.get("website_url", ""), "")

            # Dispatch via mocked webhook: assert STOP stripped and message_id populated
            self.gate.approve_outreach_item(qid, approver=adm_user, operator_id=adm_id, owner_username=adm_user, tenant_id=adm_id)
            captured_payloads = []

            def _fake_wh(url, payload, max_retries=2):
                captured_payloads.append(payload)
                return {"status": "SUCCESS"}

            with patch("core.outreach.approval_gate._send_webhook_request", side_effect=_fake_wh):
                d_res = self.gate.dispatch_approved_outreach(
                    qid, operator_id=adm_id, owner_username=adm_user, bypass_window=True, tenant_id=adm_id
                )
                self.assertTrue(d_res["success"], d_res)
            self.assertEqual(len(captured_payloads), 1)
            wh_p = captured_payloads[0]
            self.assertTrue(bool(wh_p.get("message_id")))
            self.assertNotIn("reply 'stop'", wh_p["body"].lower())
            self.assertFalse(wh_p["subject"].lower().startswith("re:"))

            # Record a hot-lead reply, then delete queue item -> verify reply & unreferenced lead cascade away
            listener = get_reply_listener()
            rep = listener.process_incoming_reply(
                sender_email=f"prospect_{self.tag}@gmail.com",
                subject="Re: Commercial Estimation & Tenders - Acme Builders",
                body="Yes I am interested",
                operator_id=adm_id,
                owner_username=adm_user,
                tenant_id=adm_id,
            )
            rep_id = rep["reply_id"]
            self.assertIsNotNone(self.mongo.db.inbox_replies.find_one({"id": rep_id}))

            del_q = self.client.delete(f"/api/outreach/queue/{qid}", headers=adm_hdrs)
            self.assertEqual(del_q.status_code, 200)
            self.assertIsNone(self.mongo.db.inbox_replies.find_one({"id": rep_id}))
            self.assertIsNone(self.mongo.db.leads.find_one({"lead_id": lead_id}))

            # Verify DELETE /api/outreach/replies/{reply_id} cleans up orphan replies too
            orphan_rid = f"orph_{self.tag}"
            self.mongo.db.inbox_replies.insert_one({
                "id": orphan_rid,
                "lead_id": f"orph_lead_{self.tag}",
                "queue_id": f"gone_q_{self.tag}",
                "sender_email": f"orph_{self.tag}@gmail.com",
                "company_name": "Orphan Co",
                "status": "HOT_LEAD",
                "is_hot_lead": 1,
                "operator_id": adm_id,
                "owner_username": adm_user,
                "tenant_id": adm_id,
                "workspace_mode": "google",
            })
            with self.db.get_connection() as sconn:
                sconn.execute(
                    """INSERT INTO inbox_replies (id, lead_id, sender_email, company_name, subject, message_body, classification, is_hot_lead, status, operator_id, owner_username, tenant_id)
                       VALUES (?, ?, ?, 'Orphan Co', 'Re: Hi', 'Yes', 'INTERESTED', 1, 'HOT_LEAD', ?, ?, ?)""",
                    (orphan_rid, f"orph_lead_{self.tag}", f"orph_{self.tag}@gmail.com", adm_id, adm_user, adm_id),
                )
                sconn.commit()
            del_rep = self.client.delete(f"/api/outreach/replies/{orphan_rid}", headers=adm_hdrs)
            self.assertEqual(del_rep.status_code, 200)
            self.assertIsNone(self.mongo.db.inbox_replies.find_one({"id": orphan_rid}))
        finally:
            with self.db.get_connection() as conn:
                for tbl in ("outreach_queue", "mailbox_rotator", "inbox_replies", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id = ?", (adm_id,))
                conn.execute("DELETE FROM followup_sequences WHERE recipient_email = ?", (f"prospect_{self.tag}@gmail.com",))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("outreach", "leads", "mailboxes", "inbox_replies", "logs"):
                    self.mongo.db[coll].delete_many({"operator_id": adm_id})

    def test_23_custom_smtp_autoport_m365_defaults_preserve_and_ui_card_fixes(self):
        """
        Verifies:
        1. Saved Microsoft 365 / Azure defaults load via GET /api/mailboxes/m365/defaults and persist across PUT updates even when blank.
        2. Custom SMTP minimal enrollment (Email + Password only) resolves custom_smtp provider (never stale 'google') and probes open ports first.
        3. UI JS preserves clean pool labels (no stale GOOGLE pill on Custom SMTP) and full wrapped Dispatch Error display.
        """
        from core.outreach.inbox_rotator import prioritize_reachable_endpoints
        import socket as _sock

        adm_id = f"adm_c23_{self.tag}"
        adm_user = f"admc23_{self.tag}"
        adm_tok = create_access_token(adm_id, adm_user, "admin", "C23 Admin")
        adm_hdrs = {"Authorization": f"Bearer {adm_tok}"}
        try:
            # 1. Enroll M365 with Azure defaults, update with blank oauth_* fields -> saved defaults stay intact
            r_m = self.client.post(
                "/api/mailboxes",
                headers=adm_hdrs,
                json={
                    "email_address": f"ops_{self.tag}@contoso.com",
                    "display_name": "Ops M365",
                    "provider": "microsoft365",
                    "smtp_password": "M365Password!1",
                    "oauth_client_id": "11111111-2222-3333-4444-555555555555",
                    "oauth_tenant_id": "contoso-tenant-id",
                    "oauth_client_secret": "top-secret-val",
                },
            )
            self.assertEqual(r_m.status_code, 200, r_m.text)
            mb_m_id = r_m.json()["id"]

            r_defs = self.client.get("/api/mailboxes/m365/defaults", headers=adm_hdrs)
            self.assertEqual(r_defs.status_code, 200)
            self.assertEqual(r_defs.json()["oauth_client_id"], "11111111-2222-3333-4444-555555555555")
            self.assertEqual(r_defs.json()["oauth_tenant_id"], "contoso-tenant-id")
            self.assertTrue(r_defs.json()["m365_oauth_configured"])

            # Blank PUT must preserve saved oauth_client_id, oauth_tenant_id, oauth_client_secret
            r_put = self.client.put(
                f"/api/mailboxes/{mb_m_id}",
                headers=adm_hdrs,
                json={
                    "display_name": "Ops M365 Renamed",
                    "provider": "microsoft365",
                    "oauth_client_id": "",
                    "oauth_tenant_id": "",
                    "oauth_client_secret": "",
                },
            )
            self.assertEqual(r_put.status_code, 200, r_put.text)
            m_doc = self.mongo.db.mailboxes.find_one({"id": mb_m_id})
            self.assertEqual(m_doc["oauth_client_id"], "11111111-2222-3333-4444-555555555555")
            self.assertEqual(m_doc["oauth_tenant_id"], "contoso-tenant-id")
            self.assertEqual(m_doc["oauth_client_secret"], "top-secret-val")

            # 2. Custom SMTP minimal enrollment in google workspace_mode -> provider strictly custom_smtp
            r_c = self.client.post(
                "/api/mailboxes",
                headers=adm_hdrs,
                json={
                    "email_address": f"hello_{self.tag}@acme-builders.com",
                    "display_name": "Acme Custom",
                    "provider": "custom_smtp",
                    "workspace_mode": "google",
                    "smtp_password": "CustomPass!2",
                },
            )
            self.assertEqual(r_c.status_code, 200, r_c.text)
            self.assertEqual(r_c.json()["provider"], "custom_smtp")
            self.assertEqual(r_c.json()["workspace_mode"], "google")

            list_r = self.client.get("/api/mailboxes?workspace_mode=google", headers=adm_hdrs)
            self.assertEqual(list_r.status_code, 200)
            c_item = next((x for x in list_r.json() if x["id"] == r_c.json()["id"]), None)
            self.assertIsNotNone(c_item)
            self.assertEqual(c_item["provider"], "custom_smtp")

            # 3. Verify prioritize_reachable_endpoints promotes open ports before blocked ones
            class _DummySock:
                def __enter__(self): return self
                def __exit__(self, *a): pass

            def _fake_create_conn(addr, timeout=1.6):
                host, port = addr
                if port == 2525:
                    return _DummySock()
                raise TimeoutError("blocked")

            cands = [("mail.acme.com", 465, "ssl"), ("mail.acme.com", 587, "starttls"), ("mail.acme.com", 2525, "starttls")]
            with patch.dict(os.environ, {"PYTEST_CURRENT_TEST": "", "NEXUS_TEST_MODE": "", "TESTING": ""}):
                with patch.object(_sock, "create_connection", side_effect=_fake_create_conn):
                    ordered = prioritize_reachable_endpoints(cands, timeout=0.5)
            self.assertEqual(ordered[0], ("mail.acme.com", 2525, "starttls"))

            # 4. Verify UI fixes exist in app.js (Web Pool badge instead of bare GOOGLE pill + Dispatch Error wrap)
            app_js_path = Path(__file__).resolve().parent / "ui" / "js" / "app.js"
            app_txt = app_js_path.read_text(encoding="utf-8")
            self.assertIn("Web Pool", app_txt)
            self.assertNotIn("lead.bounce_reason.slice(0, 25)", app_txt)
            self.assertIn("Microsoft 365 HTTPS Bridge / Webhook (Port 443)", app_txt)
        finally:
            with self.db.get_connection() as conn:
                conn.execute("DELETE FROM mailbox_rotator WHERE operator_id = ?", (adm_id,))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("mailboxes", "logs"):
                    self.mongo.db[coll].delete_many({"operator_id": adm_id})

    def test_24_m365_and_custom_https_bridge_webhooks_and_inbound_isolation(self):
        """
        Verify per-user isolated HTTPS Webhook / Bridge (Port 443) support across ONLY
        Microsoft 365 & Custom SMTP:
        1. Enrollment with webhook_url (no password required when webhook is present).
        2. /test probes HTTPS bridge cleanly (200 OK and 405 POST-only triggers -> CONNECTED / HTTPS 443)
           without invoking smtplib/imaplib.
        3. Outbound dispatch routes strictly via M365_WEBHOOK_443 / CUSTOM_WEBHOOK_443
           including mailbox_id, user_id, from_name, and accepts HTTP 202 empty body (Power Automate).
        4. POST /api/webhooks/inbound-reply enforces strict per-user mailbox_id/user_id isolation
           (403 on cross-user mismatch, 200 hot-lead ingestion -> AI Reply via webhook -> Converted).
        5. UI markers in app.js preserve Google/Gmail & Tabs 1-2 untouched while updating Tab 3 & M365/Custom forms.
        """
        import urllib.error
        from core.outreach.approval_gate import _send_webhook_request
        from auth.user_manager import get_user_manager

        adm_id = f"adm_whb_{self.tag}"
        adm_tok = create_access_token(adm_id, adm_id, "admin", "Admin Bridge")
        adm_hdrs = {"Authorization": f"Bearer {adm_tok}"}

        op_created = get_user_manager().create_operator_account(
            username=f"opwhb_{self.tag}",
            password="OpBridgePassword1!",
            full_name="Op Bridge",
            email=f"opwhb_{self.tag}@example.com",
            expiry_days=30,
            daily_scrape_quota=50,
            daily_send_quota=50,
        )
        op_id = op_created["user_id"]
        op_uname = f"opwhb_{self.tag}"
        op_tok = create_access_token(op_id, op_uname, "operator", "Op Bridge")
        op_hdrs = {"Authorization": f"Bearer {op_tok}"}

        m365_hook = "https://prod-01.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke"
        cust_hook = "https://hook.us1.make.com/custombridge123456"

        try:
            # 0. Verify _send_webhook_request parses HTTP 202 empty body (Power Automate / Make) via httpx
            class _FakeHttpxResp202:
                status_code = 202
                text = ""
                def json(self):
                    raise ValueError("empty body")

            class _FakeHttpxClient:
                def __init__(self, *a, **kw): pass
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def post(self, url, json=None):
                    return _FakeHttpxResp202()

            with patch("httpx.Client", _FakeHttpxClient):
                parsed_202 = _send_webhook_request(m365_hook, {"to": "a@b.com"}, max_retries=1)
                self.assertEqual(parsed_202.get("status"), "accepted")
                self.assertEqual(parsed_202.get("http_status"), 202)

            # 1. Enroll M365 (Admin) and Custom SMTP (Operator) mailboxes with HTTPS Bridge URL and NO password
            r_m365 = self.client.post(
                "/api/mailboxes",
                headers=adm_hdrs,
                json={
                    "email_address": f"bridge_m365_{self.tag}@outlook.com",
                    "display_name": "Bridge M365",
                    "provider": "microsoft365",
                    "workspace_mode": "google",
                    "webhook_url": m365_hook,
                    "daily_cap": 35,
                },
            )
            self.assertEqual(r_m365.status_code, 200, r_m365.text)
            m365_mb = r_m365.json()
            self.assertEqual(m365_mb["webhook_url"], m365_hook)
            self.assertEqual(m365_mb["transport_mode"], "M365_WEBHOOK_443")

            r_cust = self.client.post(
                "/api/mailboxes",
                headers=op_hdrs,
                json={
                    "email_address": f"bridge_cust_{self.tag}@acmeroofing.com",
                    "display_name": "Bridge Custom",
                    "provider": "custom_smtp",
                    "workspace_mode": "google",
                    "webhook_url": cust_hook,
                    "daily_cap": 30,
                },
            )
            self.assertEqual(r_cust.status_code, 200, r_cust.text)
            cust_mb = r_cust.json()
            self.assertEqual(cust_mb["webhook_url"], cust_hook)
            self.assertEqual(cust_mb["transport_mode"], "CUSTOM_WEBHOOK_443")

            # Also verify Operator can enroll M365 bridge AND Admin can enroll Custom bridge
            r_op_m365 = self.client.post(
                "/api/mailboxes",
                headers=op_hdrs,
                json={
                    "email_address": f"op_m365_{self.tag}@outlook.com",
                    "display_name": "Op M365",
                    "provider": "microsoft365",
                    "workspace_mode": "bluebook",
                    "webhook_url": m365_hook,
                    "daily_cap": 30,
                },
            )
            self.assertEqual(r_op_m365.status_code, 200, r_op_m365.text)
            self.assertEqual(r_op_m365.json()["transport_mode"], "M365_WEBHOOK_443")

            # 2. /test handles HTTP 405 Method Not Allowed (POST-only triggers) & 200 without smtplib
            class _Resp405(urllib.error.HTTPError):
                def __init__(self, url):
                    super().__init__(url, 405, "Method Not Allowed", {}, None)

            dns_ok = {
                "domain": "contoso.com", "spf": True, "dkim": True, "dmarc": True,
                "score": 100, "grade": "A", "status": "HEALTHY", "critical_missing": False,
                "warnings": [], "details": [],
            }
            with patch("smtplib.SMTP", side_effect=AssertionError("Must not call smtplib.SMTP")), \
                 patch("smtplib.SMTP_SSL", side_effect=AssertionError("Must not call smtplib.SMTP_SSL")), \
                 patch("imaplib.IMAP4_SSL", side_effect=AssertionError("Must not call imaplib.IMAP4_SSL")), \
                 patch("core.outreach.mx_verifier.check_sender_dns_health", return_value=dns_ok), \
                 patch("urllib.request.urlopen", side_effect=_Resp405(m365_hook)):
                t_m365 = self.client.post(f"/api/mailboxes/{m365_mb['id']}/test", headers=adm_hdrs)
                self.assertEqual(t_m365.status_code, 200, t_m365.text)
                td1 = t_m365.json()
                self.assertTrue(td1["success"], td1)
                self.assertEqual(td1["health_state"], "HEALTHY")
                self.assertEqual(td1["transport"], "M365_WEBHOOK_443")
                self.assertIn("HTTPS 443", td1["smtp"]["detail"])

            class _Resp200:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def getcode(self): return 200

            with patch("smtplib.SMTP", side_effect=AssertionError("Must not call smtplib.SMTP")), \
                 patch("urllib.request.urlopen", return_value=_Resp200()), \
                 patch("core.outreach.mx_verifier.check_sender_dns_health", return_value=dns_ok):
                t_cust = self.client.post(f"/api/mailboxes/{cust_mb['id']}/test", headers=op_hdrs)
                self.assertEqual(t_cust.status_code, 200, t_cust.text)
                td2 = t_cust.json()
                self.assertTrue(td2["success"], td2)
                self.assertEqual(td2["health_state"], "HEALTHY")
                self.assertEqual(td2["transport"], "CUSTOM_WEBHOOK_443")

            # 3. Outbound dispatch via ApprovalGate for BOTH Admin (M365) and Operator (Custom SMTP)
            captured_payloads = []

            def _fake_wh_dispatch(url, payload, max_retries=2):
                captured_payloads.append({"url": url, "json": payload})
                return {"status": "accepted", "http_status": 202}

            lead_id = f"lead_whb_{self.tag}"
            recipient_email = f"buyer_{self.tag}@targetcontractor.com"
            q_m = self.gate.queue_outreach(
                lead_id=lead_id,
                company_name="Target Contractor LLC",
                recipient=recipient_email,
                country="United States",
                niche="Roofing",
                operator_id=adm_id,
                owner_username=adm_id,
                tenant_id=adm_id,
            )
            qid = q_m["queue_id"]
            with self.db.get_connection() as conn:
                conn.execute("UPDATE outreach_queue SET mailbox_used = ?, status = 'APPROVED' WHERE id = ?", (m365_mb["email_address"], qid))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                self.mongo.db.outreach.update_one({"id": qid}, {"$set": {"mailbox_used": m365_mb["email_address"], "status": "APPROVED"}})

            with patch("core.outreach.approval_gate._send_webhook_request", side_effect=_fake_wh_dispatch), \
                 patch("smtplib.SMTP", side_effect=AssertionError("Must not use SMTP when webhook_url is set")):
                disp = self.gate.dispatch_approved_outreach(
                    qid,
                    operator_id=adm_id,
                    bypass_window=True,
                    owner_username=adm_id,
                    tenant_id=adm_id,
                )
                self.assertTrue(disp.get("success"), disp)
                self.assertEqual(disp.get("delivery_method"), "M365_WEBHOOK_443")

            self.assertEqual(len(captured_payloads), 1)
            pl = captured_payloads[0]["json"]
            msg_id = pl.get("message_id") or ""
            self.assertTrue(msg_id)
            self.assertEqual(captured_payloads[0]["url"], m365_hook)
            self.assertEqual(pl["mailbox_id"], m365_mb["id"])
            self.assertEqual(pl["user_id"], adm_id)
            self.assertEqual(pl["from_name"], "Bridge M365")
            self.assertEqual(pl["to"], recipient_email)

            # Operator dispatch using CUSTOM_WEBHOOK_443
            op_lead_id = f"lead_opwhb_{self.tag}"
            op_recipient = f"opbuyer_{self.tag}@westbuild.com"
            q_op = self.gate.queue_outreach(
                lead_id=op_lead_id,
                company_name="West Build Co",
                recipient=op_recipient,
                country="United States",
                niche="Plumbing",
                operator_id=op_id,
                owner_username=op_uname,
                tenant_id=op_id,
            )
            op_qid = q_op["queue_id"]
            with self.db.get_connection() as conn:
                conn.execute("UPDATE outreach_queue SET mailbox_used = ?, status = 'APPROVED' WHERE id = ?", (cust_mb["email_address"], op_qid))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                self.mongo.db.outreach.update_one({"id": op_qid}, {"$set": {"mailbox_used": cust_mb["email_address"], "status": "APPROVED"}})

            captured_payloads.clear()
            with patch("core.outreach.approval_gate._send_webhook_request", side_effect=_fake_wh_dispatch), \
                 patch("smtplib.SMTP", side_effect=AssertionError("Must not use SMTP when webhook_url is set")):
                disp_op = self.gate.dispatch_approved_outreach(
                    op_qid,
                    operator_id=op_id,
                    bypass_window=True,
                    owner_username=op_uname,
                    tenant_id=op_id,
                )
                self.assertTrue(disp_op.get("success"), disp_op)
                self.assertEqual(disp_op.get("delivery_method"), "CUSTOM_WEBHOOK_443")

            self.assertEqual(len(captured_payloads), 1)
            op_msg_id = captured_payloads[0]["json"].get("message_id") or ""
            self.assertTrue(op_msg_id)
            self.assertEqual(captured_payloads[0]["url"], cust_hook)
            self.assertEqual(captured_payloads[0]["json"]["mailbox_id"], cust_mb["id"])
            self.assertEqual(captured_payloads[0]["json"]["user_id"], op_id)

            # 4. Inbound reply webhook strict per-user isolation + reply ingestion + hot-reply webhook dispatch
            # Wrong user_id for m365_mb['id'] OR cust_mb['id'] MUST return 403
            r_cross = self.client.post(
                "/api/webhooks/inbound-reply",
                json={
                    "mailbox_id": m365_mb["id"],
                    "user_id": op_id,
                    "from_email": recipient_email,
                    "subject": "Re: Estimation Support",
                    "body": "Yes please send pricing.",
                },
            )
            self.assertEqual(r_cross.status_code, 403, r_cross.text)

            r_cross_adm = self.client.post(
                f"/api/webhooks/inbound-reply/{cust_mb['id']}",
                json={
                    "user_id": adm_id,
                    "from_email": op_recipient,
                    "subject": "Re: Quick question",
                    "body": "Send details please.",
                },
            )
            self.assertEqual(r_cross_adm.status_code, 403, r_cross_adm.text)

            # Valid Admin & Operator inbound replies succeed cleanly
            r_in = self.client.post(
                f"/api/webhooks/inbound-reply/{m365_mb['id']}",
                json={
                    "user_id": adm_id,
                    "from_email": recipient_email,
                    "to_email": m365_mb["email_address"],
                    "subject": "Re: Estimation Support",
                    "body": "Yes please send a quote for our upcoming roofing bid.",
                    "in_reply_to": msg_id,
                },
            )
            self.assertEqual(r_in.status_code, 200, r_in.text)
            in_data = r_in.json()
            self.assertTrue(in_data["success"], in_data)
            self.assertEqual(in_data["mailbox_id"], m365_mb["id"])
            self.assertEqual(in_data["user_id"], adm_id)

            r_in_op = self.client.post(
                f"/api/webhooks/inbound-reply/{cust_mb['id']}",
                json={
                    "user_id": op_id,
                    "from_email": op_recipient,
                    "to_email": cust_mb["email_address"],
                    "subject": "Re: Plumbing quote",
                    "body": "Yes, please send your plumbing scope.",
                    "in_reply_to": op_msg_id,
                },
            )
            self.assertEqual(r_in_op.status_code, 200, r_in_op.text)
            in_op_data = r_in_op.json()
            self.assertTrue(in_op_data["success"], in_op_data)
            self.assertEqual(in_op_data["mailbox_id"], cust_mb["id"])
            self.assertEqual(in_op_data["user_id"], op_id)

            # Verify strict visibility isolation: Operator sees only op_recipient, Admin does NOT get Operator's reply mixed into Admin view
            r_op_replies = self.client.get("/api/outreach/hot-leads?workspace_mode=google", headers=op_hdrs)
            self.assertEqual(r_op_replies.status_code, 200)
            op_rep_raw = r_op_replies.json()
            op_rep_list = op_rep_raw.get("replies", []) if isinstance(op_rep_raw, dict) else op_rep_raw
            op_reply_emails = [x.get("sender_email") for x in op_rep_list]
            self.assertNotIn(recipient_email, op_reply_emails)
            self.assertIn(op_recipient, op_reply_emails)

            r_adm_replies = self.client.get("/api/outreach/hot-leads?workspace_mode=google", headers=adm_hdrs)
            self.assertEqual(r_adm_replies.status_code, 200)
            adm_rep_raw = r_adm_replies.json()
            adm_rep_list = adm_rep_raw.get("replies", []) if isinstance(adm_rep_raw, dict) else adm_rep_raw
            adm_reply_emails = [x.get("sender_email") for x in adm_rep_list]
            self.assertIn(recipient_email, adm_reply_emails)
            self.assertNotIn(op_recipient, adm_reply_emails)

            # 1-Click AI Reply sends via Admin's M365 HTTPS bridge and Operator's Custom HTTPS bridge
            captured_payloads.clear()
            with patch("core.outreach.approval_gate._send_webhook_request", side_effect=_fake_wh_dispatch):
                r_hot = self.client.post(
                    "/api/outreach/send-hot-reply",
                    headers=adm_hdrs,
                    json={
                        "reply_id": in_data["reply_id"],
                        "recipient": recipient_email,
                        "response_body": "Great, attaching our sample estimate scope.",
                    },
                )
            self.assertEqual(r_hot.status_code, 200, r_hot.text)
            self.assertEqual(len(captured_payloads), 1)
            self.assertEqual(captured_payloads[0]["url"], m365_hook)
            self.assertEqual(captured_payloads[0]["json"]["mailbox_id"], m365_mb["id"])

            captured_payloads.clear()
            with patch("core.outreach.approval_gate._send_webhook_request", side_effect=_fake_wh_dispatch):
                r_hot_op = self.client.post(
                    "/api/outreach/send-hot-reply",
                    headers=op_hdrs,
                    json={
                        "reply_id": in_op_data["reply_id"],
                        "recipient": op_recipient,
                        "response_body": "Sending your custom plumbing takeoff details now.",
                    },
                )
            self.assertEqual(r_hot_op.status_code, 200, r_hot_op.text)
            self.assertEqual(len(captured_payloads), 1)
            self.assertEqual(captured_payloads[0]["url"], cust_hook)
            self.assertEqual(captured_payloads[0]["json"]["mailbox_id"], cust_mb["id"])
            self.assertEqual(captured_payloads[0]["json"]["user_id"], op_id)

            # Verify Rotator card & Setup Guide Tab 3 markers in app.js and Google Tab 1/2 preservation
            app_js_path = Path(__file__).resolve().parent / "ui" / "js" / "app.js"
            app_txt = app_js_path.read_text(encoding="utf-8")
            self.assertIn("M365_WEBHOOK_PAYLOAD_SCHEMA", app_txt)
            self.assertIn("/api/webhooks/inbound-reply", app_txt)
            self.assertIn("Part A —", app_txt)
            self.assertIn("Part B —", app_txt)
            self.assertIn("Part C —", app_txt)
            self.assertIn("WEBHOOK_SCRIPT_TEMPLATE", app_txt)
            self.assertIn("1. Gmail App Password & SMTP", app_txt)
            self.assertIn("2. Gmail Webhook Relay", app_txt)
        finally:
            try:
                get_user_manager().delete_operator_account(op_id)
            except Exception:
                pass
            with self.db.get_connection() as conn:
                for tbl in ("mailbox_rotator", "outreach_queue", "inbox_replies", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id IN (?, ?)", (adm_id, op_id))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("users", "mailboxes", "outreach", "outreach_queue", "inbox_replies", "leads", "logs"):
                    self.mongo.db[coll].delete_many({"operator_id": {"$in": [adm_id, op_id]}})
                self.mongo.db.users.delete_many({"id": op_id})
                self.mongo.db.leads.delete_many({"id": {"$in": [f"lead_whb_{self.tag}", f"lead_opwhb_{self.tag}"]}})

    def test_25_provider_pool_isolation_make_bundle_watch_sync_and_guide(self):
        """
        Verifies fixes for logged Nexus-Pulse + Make.com + M365 bugs across BOTH Admin & Operator levels:
        1. Cross-provider isolation: blocks @outlook.com under Google / Gmail, blocks @gmail.com and
           script.google.com under Microsoft 365 / Custom SMTP, preserves workspace_mode across PUT updates,
           and prevents Make.com / custom webhooks from misdetecting as Google.
        2. Make.com Watch Messages inbound payload parsing (nested 'from.emailAddress.address', 'bodyPreview',
           'internetMessageId') + workspace_mode propagation.
        3. Sync Replies Now (/api/outreach/sync-replies) + M365 inbound_webhook_url HTTP Pull:
           - M365 Push Bridge returns clean active status without imap.gmail.com fallback or IMAP credential errors.
           - M365 Inbound Pull URL fetches replies cleanly on Sync without touching Gmail IMAP.
           - Hot Reply dispatch prefers the originating M365 mailbox over sibling Google mailboxes.
        4. UI guards, per-provider isolated modal draft buckets (newMbDrafts/editMbDrafts), Make.com
           BundleValidationError mapping fix (+ Add item / {{1.to}}), and Watch Messages guide in Setup Tab 3
           while preserving Gmail Tabs 1 & 2 intact.
        """
        from auth.user_manager import get_user_manager
        from core.outreach.inbox_rotator import detect_mailbox_provider
        from core.outreach.reply_listener import get_reply_listener

        self.assertEqual(
            detect_mailbox_provider("sales@custombuild.com", explicit_provider=None, webhook_url="https://hook.eu1.make.com/abc123"),
            "custom_smtp",
        )
        self.assertEqual(
            detect_mailbox_provider("sales@custombuild.com", explicit_provider=None, webhook_url="https://prod-01.westus.logic.azure.com/invoke"),
            "microsoft365",
        )

        adm_id = f"adm_mk_{self.tag}"
        adm_tok = create_access_token(adm_id, adm_id, "admin", "Admin Make")
        adm_hdrs = {"Authorization": f"Bearer {adm_tok}"}

        op_created = get_user_manager().create_operator_account(
            username=f"opmk_{self.tag}",
            password="OpMakePassword1!",
            full_name="Op Make",
            email=f"opmk_{self.tag}@example.com",
            expiry_days=30,
            daily_scrape_quota=50,
            daily_send_quota=50,
            bluebook_access=True,
        )
        op_id = op_created["user_id"]
        op_uname = f"opmk_{self.tag}"
        op_tok = create_access_token(op_id, op_uname, "operator", "Op Make")
        op_hdrs = {"Authorization": f"Bearer {op_tok}"}

        make_wh = "https://hook.eu1.make.com/g8m7h3tuw7orrgdfkcu32d6"
        inb_pull = "https://hook.eu1.make.com/inbound_pull_replies_123"

        try:
            # 1. Cross-provider rejection (Google <-> M365/Custom)
            r_bad1 = self.client.post("/api/mailboxes", headers=adm_hdrs, json={
                "email_address": f"bad_{self.tag}@outlook.com",
                "display_name": "Wrong Provider",
                "provider": "google",
                "smtp_password": "pwd",
            })
            self.assertEqual(r_bad1.status_code, 400, r_bad1.text)

            r_bad2 = self.client.post("/api/mailboxes", headers=op_hdrs, json={
                "email_address": f"bad_{self.tag}@gmail.com",
                "display_name": "Wrong M365",
                "provider": "microsoft365",
                "webhook_url": make_wh,
            })
            self.assertEqual(r_bad2.status_code, 400, r_bad2.text)

            r_bad3 = self.client.post("/api/mailboxes", headers=op_hdrs, json={
                "email_address": f"bad_{self.tag}@outlook.com",
                "display_name": "Apps Script On M365",
                "provider": "microsoft365",
                "webhook_url": "https://script.google.com/macros/s/wrong/exec",
            })
            self.assertEqual(r_bad3.status_code, 400, r_bad3.text)

            # 2. Enroll BOTH Gmail & M365 mailboxes for Admin (M365 in bluebook pool + Make webhook) and Operator
            r_gm = self.client.post("/api/mailboxes", headers=adm_hdrs, json={
                "email_address": f"gm_{self.tag}@gmail.com",
                "display_name": "Admin Gmail",
                "provider": "google",
                "workspace_mode": "google",
                "smtp_password": "gm_app_password",
                "webhook_url": "https://script.google.com/macros/s/gm_exec/exec",
            })
            self.assertEqual(r_gm.status_code, 200, r_gm.text)

            r_m365 = self.client.post("/api/mailboxes", headers=adm_hdrs, json={
                "email_address": f"m365mk_{self.tag}@outlook.com",
                "display_name": "Admin M365 Make",
                "provider": "microsoft365",
                "workspace_mode": "bluebook",
                "webhook_url": make_wh,
                "inbound_webhook_url": inb_pull,
            })
            self.assertEqual(r_m365.status_code, 200, r_m365.text)
            m365_mb = r_m365.json()
            self.assertEqual(m365_mb["workspace_mode"], "bluebook")
            self.assertEqual(m365_mb["inbound_webhook_url"], inb_pull)

            # Operator M365 push-bridge enrollment in bluebook pool + PUT preserves workspace_mode & rejects gmail host leakage
            r_op_m365 = self.client.post("/api/mailboxes", headers=op_hdrs, json={
                "email_address": f"opmk_{self.tag}@outlook.com",
                "display_name": "Op M365 Make",
                "provider": "microsoft365",
                "workspace_mode": "bluebook",
                "webhook_url": make_wh,
            })
            self.assertEqual(r_op_m365.status_code, 200, r_op_m365.text)
            op_mb = r_op_m365.json()

            r_upd = self.client.put(f"/api/mailboxes/{op_mb['id']}", headers=op_hdrs, json={
                "workspace_mode": "all",
                "smtp_host": "smtp.gmail.com",
            })
            self.assertEqual(r_upd.status_code, 400, r_upd.text)

            r_upd_ok = self.client.put(f"/api/mailboxes/{op_mb['id']}", headers=op_hdrs, json={
                "workspace_mode": "bluebook",
                "inbound_webhook_url": inb_pull,
            })
            self.assertEqual(r_upd_ok.status_code, 200, r_upd_ok.text)
            self.assertEqual(r_upd_ok.json().get("workspace_mode"), "bluebook")
            self.assertEqual(r_upd_ok.json().get("inbound_webhook_url"), inb_pull)

            # 3. Sync Replies Now for M365 Push-Bridge Operator (no password/OAuth/pull URL temporarily cleared) returns clean push-bridge note without Missing IMAP error
            self.client.put(f"/api/mailboxes/{op_mb['id']}", headers=op_hdrs, json={"inbound_webhook_url": ""})
            with patch("imaplib.IMAP4_SSL", side_effect=AssertionError("Push bridge M365 must NOT dial imap.gmail.com")):
                r_sync_op = self.client.post("/api/outreach/sync-replies?workspace_mode=bluebook", headers=op_hdrs)
                self.assertEqual(r_sync_op.status_code, 200, r_sync_op.text)
                sd = r_sync_op.json()
                self.assertTrue(sd["success"], sd)
                self.assertEqual(sd["errors"], [])
                self.assertTrue(any("Push Bridge active" in n for n in sd.get("bridge_notes", [])), sd)

            # 4. Make.com Watch Messages nested payload parsing + Hot Reply routes back via originating M365 mailbox (NOT Admin Gmail)
            lead_id = f"lead_mk_{self.tag}"
            buyer_email = f"buyer_mk_{self.tag}@roofer.com"
            q_item = self.gate.queue_outreach(
                lead_id=lead_id,
                company_name="Make Roofing Co",
                recipient=buyer_email,
                country="United States",
                niche="Roofing",
                operator_id=adm_id,
                owner_username=adm_id,
                tenant_id=adm_id,
                workspace_mode="bluebook",
            )
            qid = q_item["queue_id"]
            with self.db.get_connection() as conn:
                conn.execute(
                    "UPDATE outreach_queue SET mailbox_used = ?, status = 'SENT', message_id = ? WHERE id = ?",
                    (m365_mb["email_address"], f"<mk-{self.tag}@outlook.com>", qid),
                )
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                self.mongo.db.outreach.update_one(
                    {"id": qid},
                    {"$set": {"mailbox_used": m365_mb["email_address"], "status": "SENT", "message_id": f"<mk-{self.tag}@outlook.com>", "workspace_mode": "bluebook"}},
                )

            r_watch = self.client.post(f"/api/webhooks/inbound-reply/{m365_mb['id']}", json={
                "user_id": adm_id,
                "from": {"emailAddress": {"address": buyer_email}},
                "subject": "Re: Quick question",
                "bodyPreview": "Yes please send estimating rates for our bid.",
                "internetMessageId": f"<mk-rep-{self.tag}@roofer.com>",
            })
            self.assertEqual(r_watch.status_code, 200, r_watch.text)
            wd = r_watch.json()
            self.assertTrue(wd["success"], wd)
            self.assertTrue(wd["is_hot_lead"], wd)

            # 1-Click AI Hot Reply uses Admin's M365 Make webhook (NOT Admin's Gmail mailbox)
            captured = []
            with patch("core.outreach.approval_gate._send_webhook_request", side_effect=lambda u, p, max_retries=2: (captured.append((u, p)) or {"status": "accepted"})):
                r_hr = self.client.post("/api/outreach/send-hot-reply", headers=adm_hdrs, json={
                    "reply_id": wd["reply_id"],
                    "recipient": buyer_email,
                    "response_body": "Here is our commercial roofing estimate breakdown.",
                })
            self.assertEqual(r_hr.status_code, 200, r_hr.text)
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0][0], make_wh)
            self.assertEqual(captured[0][1]["from_email"], m365_mb["email_address"])

            # 5. M365 Inbound Pull URL (inbound_webhook_url) syncs replies in poll_enrolled_inboxes without imap.gmail.com
            pull_sender = f"pull_buyer_{self.tag}@builder.com"
            outer_tag = self.tag
            class _FakePullResp:
                status_code = 200
                def json(self):
                    return {"replies": [{
                        "from": {"emailAddress": {"address": pull_sender}},
                        "subject": "Re: Project estimate",
                        "bodyPreview": "Yes interested, send scope.",
                        "internetMessageId": f"<pull-msg-{outer_tag}@builder.com>",
                    }]}
            class _FakePullClient:
                def __init__(self, *a, **kw): pass
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def get(self, url, params=None): return _FakePullResp()
                def post(self, url, json=None): return _FakePullResp()

            with patch("httpx.Client", _FakePullClient), \
                 patch("imaplib.IMAP4_SSL", side_effect=AssertionError("Must not poll Gmail IMAP for M365 bluebook")):
                pull_res = get_reply_listener().poll_enrolled_inboxes(
                    operator_id=adm_id,
                    owner_username=adm_id,
                    is_admin=True,
                    tenant_id=adm_id,
                    workspace_mode="bluebook",
                )
            self.assertTrue(pull_res["success"], pull_res)
            self.assertEqual(pull_res["processed_count"], 1, pull_res)
            self.assertEqual(pull_res["processed"][0]["sender_email"], pull_sender)

            # 6. UI assertions in app.js
            app_txt = (Path(__file__).resolve().parent / "ui" / "js" / "app.js").read_text(encoding="utf-8")
            self.assertIn("makeFreshProviderDraft", app_txt)
            self.assertIn("validateProviderEmailInput", app_txt)
            self.assertIn("newMbDrafts", app_txt)
            self.assertIn("editMbDrafts", app_txt)
            self.assertIn("BundleValidationError", app_txt)
            self.assertIn("+ Add item", app_txt)
            self.assertIn("{{1.to}}", app_txt)
            self.assertIn("Watch Messages", app_txt)
            self.assertIn("M365_INBOUND_WATCH_SCHEMA", app_txt)
            self.assertIn("WEBHOOK_SCRIPT_TEMPLATE", app_txt)
        finally:
            try:
                get_user_manager().delete_operator_account(op_id)
            except Exception:
                pass
            with self.db.get_connection() as conn:
                for tbl in ("mailbox_rotator", "outreach_queue", "inbox_replies", "vault_leads"):
                    conn.execute(f"DELETE FROM {tbl} WHERE operator_id IN (?, ?)", (adm_id, op_id))
                conn.commit()
            if self.mongo and self.mongo.db is not None:
                for coll in ("users", "mailboxes", "outreach", "outreach_queue", "inbox_replies", "leads", "logs"):
                    self.mongo.db[coll].delete_many({"operator_id": {"$in": [adm_id, op_id]}})
                self.mongo.db.users.delete_many({"id": op_id})
                self.mongo.db.leads.delete_many({"id": f"lead_mk_{self.tag}"})

    def test_26_full_qa_audit_fixes_50states_pipeline_actions_scraper_and_antispam(self):
        import asyncio
        import re as _re
        from core.agents.scraper_agent import SearchDiscoveryAgent
        from core.hygiene.lead_validator import LeadValidationFilter
        from core.outreach.dedup_engine import is_historically_seen

        # 1. Scraper query hygiene: keep linkedin.com/company path, no OR chains, no job title on primary company query
        simple = SearchDiscoveryAgent.to_simple_query("site:linkedin.com/company Roofing Houston")
        self.assertIn("linkedin.com/company", simple)
        li_q = SearchDiscoveryAgent.build_linkedin_queries("company", "Estimator", "Roofing", "Houston, Texas")
        self.assertNotIn("Estimator", li_q[0])
        self.assertTrue(all(" OR " not in q for q in li_q), li_q)
        li_exec = SearchDiscoveryAgent.build_linkedin_queries("executives", "", "Construction", "Texas")
        self.assertTrue(all(" OR " not in q for q in li_exec), li_exec)

        # 2. Non-free-tier HTTP 400 on site: query retries num=10 FIRST with site: intact (no global fallback poisoning)
        agent = SearchDiscoveryAgent(serper_api_key="test_k", query_mode="auto")
        sent = []

        class _R:
            def __init__(self, code, data, text=""):
                self.status_code, self._d, self.text = code, data, text

            def json(self):
                return self._d

        class _C:
            async def post(self, url, json=None, headers=None, timeout=None):
                sent.append((json or {}).get("q"), ) if False else sent.append(((json or {}).get("q"), (json or {}).get("num")))
                if (json or {}).get("num", 10) > 10:
                    return _R(400, {}, '{"message": "num too large"}')
                return _R(200, {"organic": [{"link": "https://www.linkedin.com/company/acme-roofing", "title": "Acme Roofing"}]})

        items = asyncio.run(agent.query_serper_search("site:linkedin.com/company Roofing Houston", "United States", page=1, client=_C(), num=20))
        self.assertEqual(len(items), 1)
        self.assertEqual(sent[-1], ("site:linkedin.com/company Roofing Houston", 10))
        self.assertFalse(agent._free_tier_fallback_active)

        # 3. CTA headline company names fall back cleanly
        cleaned = LeadValidationFilter.clean_company_name("Schedule a Remodeling Consultation & Quote", "level1gc.com")
        self.assertNotIn("Schedule", cleaned or "")

        # 4. Anti-spam copy: no raw search tokens / "Local" placeholder in rendered default template
        rendered = self.tpl_mgr.match_and_render_template(
            operator_id=f"no_tpl_{self.tag}", niche="Roofing gmail.com", company_name="Acme Roofing",
            recipient_email=f"info_{self.tag}@acmeroofing.com", country="Texas", city="", workspace_mode="google",
        )
        self.assertNotIn("gmail.com", rendered["body"].lower())
        self.assertNotIn("Local,", rendered["body"])
        gate_src = (Path(__file__).resolve().parent / "core" / "outreach" / "approval_gate.py").read_text(encoding="utf-8")
        self.assertIn('MIMEMultipart("alternative")', gate_src)
        self.assertIn('payload["html_body"] = html_body', gate_src)
        self.assertNotIn("smart_reply_to or c_sender", gate_src)

        # 5. Pipeline single & bulk actions (Operator + Admin parity, strict cross-user isolation)
        op_q = self.gate.queue_outreach(
            lead_id=f"l_pa_{self.tag}", company_name="Pipeline Op Roofing", recipient=f"pa_{self.tag}@pipeop-roof.com",
            country="United States", niche="Roofing", operator_id=self.op_id, owner_username=self.op_user,
            tenant_id=self.op_id, workspace_mode="google", website_url="https://pipeop-roof.com", phone_number="N/A",
        )
        adm_q = self.gate.queue_outreach(
            lead_id=f"l_pb_{self.tag}", company_name="Pipeline Admin Roofing", recipient=f"pb_{self.tag}@pipeadm-roof.com",
            country="United States", niche="Roofing", operator_id=self.admin_id, owner_username=self.admin_user,
            tenant_id=self.admin_id, workspace_mode="google", website_url="https://pipeadm-roof.com", phone_number="N/A",
        )
        op_qid, adm_qid = op_q["queue_id"], adm_q["queue_id"]
        self.assertTrue(op_qid and adm_qid)

        # Mode-scoped dedup: google lead does not block the same email in bluebook
        with self.db.get_connection() as conn:
            seen_g, _ = is_historically_seen("", f"pa_{self.tag}@pipeop-roof.com", conn, owner_username=self.op_user, operator_id=self.op_id, workspace_mode="google")
            seen_b, _ = is_historically_seen("", f"pa_{self.tag}@pipeop-roof.com", conn, owner_username=self.op_user, operator_id=self.op_id, workspace_mode="bluebook")
        self.assertTrue(seen_g)
        self.assertFalse(seen_b)

        # Cross-user isolation: operator cannot touch admin card, admin cannot touch operator card
        r_x1 = self.client.post(f"/api/outreach/pipeline/{adm_qid}/action", headers=self.op_headers, json={"action": "archive"})
        r_x2 = self.client.post(f"/api/outreach/pipeline/{op_qid}/action", headers=self.admin_headers, json={"action": "archive"})
        self.assertEqual(r_x1.status_code, 403, r_x1.text)
        self.assertEqual(r_x2.status_code, 403, r_x2.text)

        def _kanban(hdrs, archived=False):
            qs = "?workspace_mode=google" + ("&include_archived=true" if archived else "")
            return {x.get("id"): x for x in self.client.get(f"/api/kanban/leads{qs}", headers=hdrs).json()}

        for hdrs, qid in ((self.op_headers, op_qid), (self.admin_headers, adm_qid)):
            r_a = self.client.post(f"/api/outreach/pipeline/{qid}/action", headers=hdrs, json={"action": "archive"})
            self.assertEqual(r_a.status_code, 200, r_a.text)
            self.assertNotIn(qid, _kanban(hdrs))
            self.assertTrue(_kanban(hdrs, archived=True)[qid]["is_archived"])
            r_u = self.client.post(f"/api/outreach/pipeline/{qid}/action", headers=hdrs, json={"action": "unarchive"})
            self.assertEqual(r_u.status_code, 200, r_u.text)
            self.assertIn(qid, _kanban(hdrs))
            r_c = self.client.post(f"/api/outreach/pipeline/{qid}/action", headers=hdrs, json={"action": "move_converted"})
            self.assertEqual(r_c.json()["status"], "CLOSED")
            r_r = self.client.post(f"/api/outreach/pipeline/{qid}/action", headers=hdrs, json={"action": "retry_gate"})
            self.assertEqual(r_r.json()["status"], "PENDING_APPROVAL")
            r_s = self.client.post(f"/api/outreach/pipeline/{qid}/action", headers=hdrs, json={"action": "move_sent"})
            self.assertEqual(r_s.status_code, 200, r_s.text)

        r_bulk = self.client.post("/api/outreach/pipeline/bulk-action", headers=self.op_headers, json={"action": "archive_dispatched", "workspace_mode": "google"})
        self.assertEqual(r_bulk.status_code, 200, r_bulk.text)
        self.assertGreaterEqual(r_bulk.json()["affected_count"], 1)
        self.assertNotIn(op_qid, _kanban(self.op_headers))
        self.assertIn(adm_qid, _kanban(self.admin_headers))  # admin card untouched by operator bulk action
        r_un = self.client.post("/api/outreach/pipeline/bulk-action", headers=self.op_headers, json={"action": "unarchive_all", "workspace_mode": "google"})
        self.assertEqual(r_un.status_code, 200, r_un.text)
        self.assertIn(op_qid, _kanban(self.op_headers))
        bad = self.client.post("/api/outreach/pipeline/bulk-action", headers=self.op_headers, json={"action": "nuke_all", "workspace_mode": "google"})
        self.assertEqual(bad.status_code, 400)

        for hdrs, qid in ((self.op_headers, op_qid), (self.admin_headers, adm_qid)):
            r_d = self.client.post(f"/api/outreach/pipeline/{qid}/action", headers=hdrs, json={"action": "delete"})
            self.assertEqual(r_d.status_code, 200, r_d.text)
            r_gone = self.client.post(f"/api/outreach/pipeline/{qid}/action", headers=hdrs, json={"action": "archive"})
            self.assertEqual(r_gone.status_code, 404, r_gone.text)

        # 6. Frontend markers: all 50 US states mapped, pipeline controls, Gmail guide intact
        app_txt = (Path(__file__).resolve().parent / "ui" / "js" / "app.js").read_text(encoding="utf-8")
        m_block = _re.search(r"const US_STATE_CITIES_MAP = \{(.*?)\n\};", app_txt, _re.S)
        self.assertIsNotNone(m_block)
        self.assertEqual(len(_re.findall(r'^\s*"[a-z ]+":\s*\[', m_block.group(1), _re.M)), 50)
        for marker in ("handleBluebookStateChange", "LINKEDIN_COUNTRY_LOCATIONS_MAP", "LINKEDIN_ROLE_BY_TYPE_MAP",
                       "Archive Dispatched", "Show Archived", "handlePipelineCardAction", "handleBulkPipelineAction",
                       "selectedPipelineLead", "preserved_count", "WEBHOOK_SCRIPT_TEMPLATE"):
            self.assertIn(marker, app_txt)
        self.assertNotIn(".toUpperCase().strip()", app_txt)

    def test_27_deliverability_headers_make_unescaped_webhook_and_3mode_yield(self):
        import asyncio
        import email as _py_email
        from core.agents.scraper_agent import DeepScraperAgent, SearchDiscoveryAgent

        # 1. Expanded anti-spam detector + sanitizer
        audit = self.tpl_mgr.analyze_spam_triggers(
            "FREE URGENT OFFER!!!",
            "<table><tr><td>ACT NOW $$$ visit https://a.test and https://b.test</td></tr></table>",
        )
        self.assertFalse(audit["is_safe"])
        self.assertTrue(any("Excessive links" in w for w in audit["warnings"]), audit["warnings"])
        self.assertTrue(any("Heavy HTML" in w for w in audit["warnings"]), audit["warnings"])
        self.assertTrue(any("opt-out" in w.lower() for w in audit["warnings"]), audit["warnings"])

        san = self.tpl_mgr.sanitize_content(
            "URGENT COMMERCIAL ESTIMATING!!!",
            "Hello B2B HVAC team, we offer AMAZING GUARANTEED estimating $$$.",
        )
        self.assertNotIn("!!!", san["subject"])
        self.assertIn("B2B", san["body"])
        self.assertIn("HVAC", san["body"])
        self.assertNotIn("AMAZING", san["body"])
        self.assertNotIn("$$$", san["body"])

        # 2. Outgoing SMTP MIME headers (From, Reply-To, Message-ID, Date, MIME-Version, multipart/alternative text+html)
        mb_a = self.rotator.enroll_mailbox(
            email_address=f"sender_a_{self.tag}@outlook.com",
            display_name="H.Huddair",
            daily_limit=40,
            operator_id=self.admin_id,
            owner_username=self.admin_user,
            smtp_host="smtp-mail.outlook.com",
            smtp_port=587,
            smtp_password="app-password-a",
            tenant_id=self.admin_id,
            provider="custom_smtp",
            workspace_mode="google",
        )
        mb_b = self.rotator.enroll_mailbox(
            email_address=f"sender_b_{self.tag}@outlook.com",
            display_name="H.Huddair",
            daily_limit=40,
            operator_id=self.admin_id,
            owner_username=self.admin_user,
            smtp_host="smtp-mail.outlook.com",
            smtp_port=587,
            smtp_password="app-password-b",
            tenant_id=self.admin_id,
            provider="custom_smtp",
            workspace_mode="google",
        )
        q1 = self.gate.queue_outreach(
            lead_id=f"l_deliv1_{self.tag}", company_name="Alpha Steel LLC", recipient=f"bid1_{self.tag}@alphasteel-tx.com",
            country="United States", niche="Structural Steel", operator_id=self.admin_id, owner_username=self.admin_user,
            tenant_id=self.admin_id, workspace_mode="google",
        )
        q2 = self.gate.queue_outreach(
            lead_id=f"l_deliv2_{self.tag}", company_name="Beta Steel LLC", recipient=f"bid2_{self.tag}@betasteel-tx.com",
            country="United States", niche="Structural Steel", operator_id=self.admin_id, owner_username=self.admin_user,
            tenant_id=self.admin_id, workspace_mode="google",
        )
        self.assertTrue(q1.get("queue_id") and q2.get("queue_id"), (q1, q2))
        captured_mimes = []

        class _FakeSMTP:
            def __init__(self, *a, **kw): pass
            def ehlo(self): pass
            def starttls(self): pass
            def login(self, u, p): pass
            def sendmail(self, frm, to_list, raw_msg):
                captured_mimes.append((frm, raw_msg))
                return {}
            def quit(self): pass
            def close(self): pass

        with patch("smtplib.SMTP", _FakeSMTP), patch("smtplib.SMTP_SSL", _FakeSMTP), \
             patch("core.outreach.inbox_rotator.prioritize_reachable_endpoints", side_effect=lambda cands, **kw: cands):
            d1 = self.gate.dispatch_approved_outreach(q1["queue_id"], operator_id=self.admin_id, owner_username=self.admin_user, tenant_id=self.admin_id)
            d2 = self.gate.dispatch_approved_outreach(q2["queue_id"], operator_id=self.admin_id, owner_username=self.admin_user, tenant_id=self.admin_id)
        self.assertTrue(d1["success"], d1)
        self.assertTrue(d2["success"], d2)
        # Round-robin rotated between mailbox A and mailbox B
        self.assertNotEqual(d1["dispatched_via"], d2["dispatched_via"])
        parsed = _py_email.message_from_string(captured_mimes[0][1])
        self.assertIn(captured_mimes[0][0], parsed["From"])
        self.assertIn(captured_mimes[0][0], parsed["Reply-To"])
        self.assertTrue(parsed["Message-ID"] and "@" in parsed["Message-ID"])
        self.assertTrue(parsed["Date"])
        self.assertEqual(parsed["MIME-Version"], "1.0")
        self.assertEqual(parsed.get_content_type(), "multipart/alternative")
        subtypes = [p.get_content_type() for p in parsed.get_payload()]
        self.assertEqual(subtypes, ["text/plain", "text/html"])

        # 3. Make.com + Outlook inbound reply webhook with UNESCAPED quotes, raw newlines, special chars & receivedAt
        m365_mb = self.rotator.enroll_mailbox(
            email_address=f"outlook_wh_{self.tag}@outlook.com",
            display_name="Nexus Outlook",
            daily_limit=45,
            operator_id=self.admin_id,
            owner_username=self.admin_user,
            tenant_id=self.admin_id,
            provider="microsoft365",
            webhook_url="https://hook.eu1.make.com/test-m365-bridge",
            workspace_mode="bluebook",
        )
        malformed_make_body = (
            '{\n'
            f'  "from": "Buyer Team <buyer_{self.tag}@contractor-bid.com>",\n'
            '  "subject": "Re: Quick question — \\"Roofing\\" bid",\n'
            '  "body": "Hi Huddair,\r\nYes, we said "very interested" in pricing & takeoff!\r\nPlease send details — thanks!",\n'
            '  "receivedAt": "2026-12-21T20:15:30Z"\n'
            '}'
        ).encode("utf-8")
        r_wh = self.client.post(
            f"/api/webhooks/inbound-reply/{m365_mb['id']}",
            content=malformed_make_body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(r_wh.status_code, 200, r_wh.text)
        wh_json = r_wh.json()
        self.assertTrue(wh_json["success"])
        self.assertEqual(wh_json["status"], "saved")
        self.assertEqual(wh_json["sender_email"], f"buyer_{self.tag}@contractor-bid.com")
        self.assertEqual(wh_json["parse_mode"], "tolerant_key_extractor")
        self.assertTrue(wh_json["is_hot_lead"])
        self.assertTrue(wh_json["received_at"].startswith("2026-12-21T20:15:30"))

        # Verify persisted in MongoDB & surfaced cleanly on Sync Replies Now
        if self.mongo and self.mongo.db is not None:
            saved_doc = self.mongo.db.inbox_replies.find_one({"id": wh_json["reply_id"]})
            self.assertIsNotNone(saved_doc)
            self.assertEqual(saved_doc.get("mailbox_id"), m365_mb["id"])
            self.assertIn("very interested", saved_doc.get("message_body", ""))
        sync_res = self.listener.poll_enrolled_inboxes(
            operator_id=self.admin_id, owner_username=self.admin_user,
            is_admin=True, tenant_id=self.admin_id, workspace_mode="bluebook",
        )
        self.assertTrue(any("HTTPS Push Bridge active" in n for n in (sync_res.get("bridge_notes") or [])), sync_res)

        # 4. Scraper JS/SPA domain-email recovery + LinkedIn direct fallback support
        scraper = DeepScraperAgent(timeout_seconds=4.0)

        class _FakeDisc:
            async def query_serper_search(self, q, country, page=1, client=None, num=5, is_cancelled=None):
                if "spa-contractor.com" in q:
                    return [{"title": "SPA Contractor", "link": "https://spa-contractor.com", "snippet": "Contact estimating@spa-contractor.com for commercial bids"}]
                if "Apex Roofing" in q:
                    return [{"title": "Apex Roofing", "link": "https://apexroofing-tx.com", "snippet": "Email bids@apexroofing-tx.com or call (713) 555-0199"}]
                return []

        class _FakeHtmlResp:
            status_code = 200
            url = "https://spa-contractor.com"
            headers = {"content-type": "text/html"}
            text = "<html><head><title>SPA Contractor LLC</title></head><body><h1>SPA Contractor</h1><p>Use our JS form.</p></body></html>"

        class _FakeAsyncClient:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def get(self, url, **kw): return _FakeHtmlResp()

        with patch("core.agents.scraper_agent.httpx.AsyncClient", _FakeAsyncClient):
            spa_lead = asyncio.run(scraper.scrape_url(
                "https://spa-contractor.com", country="United States", city="Houston",
                niche="Commercial Construction", discovery_agent=_FakeDisc(),
            ))
        self.assertIsNotNone(spa_lead)
        self.assertEqual(spa_lead.primary_email, "estimating@spa-contractor.com")

        # LinkedIn fallback recovers email from public snippet when company site has no static email
        with patch.object(scraper, "scrape_url", return_value=None):
            li_lead = asyncio.run(scraper._scrape_linkedin_candidate(
                url="https://www.linkedin.com/company/apex-roofing-tx",
                discovery_agent=_FakeDisc(),
                country="United States",
                city="Houston",
                niche="Roofing",
                known_metadata={"title": "Apex Roofing | LinkedIn", "snippet": "Commercial roofing contractor in Houston"},
            ))
        self.assertIsNotNone(li_lead)
        self.assertEqual(li_lead.primary_email, "bids@apexroofing-tx.com")
        self.assertEqual(li_lead.workspace_mode, "linkedin")


if __name__ == "__main__":
    unittest.main()
