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


if __name__ == "__main__":
    unittest.main()
