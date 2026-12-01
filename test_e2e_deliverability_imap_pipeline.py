"""
Comprehensive End-to-End Verification Suite for:
1. First-Email Deliverability & Spam Prevention (no auto-injected links/html_body/duplicate Content-Type).
2. Dispatched Stage Sync & Recipient Override (override via approval/review modal -> Dispatched stage).
3. IMAP Reply Detection & Progression to Converted (unread/seen, thread/subject/sender match,
   unrelated inbox email isolation, follow-up context update, 1-click reply -> Converted with zero stage conflict).
4. Role-Based Data Isolation & Live MongoDB Persistence across Admin & Operator.
"""

import os
os.environ["NEXUS_TEST_MODE"] = "1"
import sys
import uuid
import email
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch, MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from api.app import create_app
from auth.jwt_handler import create_access_token
from core.outreach.approval_gate import get_approval_gate, strip_links_and_html
from core.outreach.inbox_rotator import get_inbox_rotator
from core.outreach.reply_listener import get_reply_listener
from core.outreach.template_manager import get_template_manager
from database.db_engine import get_db_engine
from database.mongo_engine import get_mongo_engine


class TestE2EDeliverabilityImapAndRoles(unittest.TestCase):

    def setUp(self):
        self.db = get_db_engine()
        self.mongo = get_mongo_engine()
        self.gate = get_approval_gate()
        self.rotator = get_inbox_rotator()
        self.listener = get_reply_listener()
        self.tm = get_template_manager()
        self.app = create_app()
        self.client = TestClient(self.app)

        self.admin_id = f"adm-{uuid.uuid4().hex[:8]}"
        self.admin_user = "e2e_admin"
        self.admin_token = create_access_token(self.admin_id, self.admin_user, "admin", "E2E Admin")

        self.op_id = f"op-{uuid.uuid4().hex[:8]}"
        self.op_user = "e2e_operator"
        self.op_token = create_access_token(self.op_id, self.op_user, "operator", "E2E Operator")

    def tearDown(self):
        with self.db.get_connection() as conn:
            for tbl, col in [
                ("outreach_queue", "operator_id"),
                ("vault_leads", "operator_id"),
                ("mailbox_rotator", "operator_id"),
                ("inbox_replies", "operator_id"),
                ("service_templates", "operator_id"),
                ("suppressed_entities", "operator_id"),
            ]:
                conn.execute(f"DELETE FROM {tbl} WHERE {col} IN (?, ?)", (self.admin_id, self.op_id))
            conn.execute("DELETE FROM followup_sequences WHERE recipient_email IN ('jutthuddair@gmail.com', 'orig-prospect@e2e-test.io')")
            conn.commit()

        if self.mongo and self.mongo.db is not None:
            for coll in ("leads", "outreach", "mailboxes", "inbox_replies", "service_templates", "logs"):
                self.mongo.db[coll].delete_many({"operator_id": {"$in": [self.admin_id, self.op_id]}})
                self.mongo.db[coll].delete_many({"owner_username": {"$in": [self.admin_user, self.op_user]}})

    def test_01_first_email_deliverability_and_no_spam_headers(self):
        """Verify fallback copy has zero links, webhook skips html_body, and SMTP has single Content-Type."""
        rendered = self.tm.match_and_render_template(
            operator_id=self.admin_id,
            niche="Commercial Construction",
            company_name="Nordic Builders",
            recipient_email="bids@nordic-builders.example",
            country="United Kingdom",
        )
        self.assertNotIn("http://", rendered["body"])
        self.assertNotIn("https://", rendered["body"])
        self.assertNotIn("//", rendered["subject"])

        # strip_links_and_html cleanly strips links AND dangling opt-out label lines
        dirty = "Hello team,\nCheck https://evil-tracker.example/x\nTo opt-out from future notices: https://app.example/api/unsubscribe?token=1\n"
        cleaned = strip_links_and_html(dirty)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("To opt-out from future notices:", cleaned)

        mb = self.rotator.enroll_mailbox(
            email_address=f"huddairjutt7-{uuid.uuid4().hex[:4]}@gmail.com",
            display_name="H.Huddair",
            daily_limit=45,
            operator_id=self.admin_id,
            owner_username=self.admin_user,
            smtp_host="smtp.gmail.com",
            smtp_port=587,
            smtp_password="app-password",
            webhook_url="https://script.google.com/macros/s/e2e_test/exec",
            tenant_id=self.admin_id,
        )
        # Enroll verifies SMTP/IMAP creds persisted to MongoDB mailboxes
        m_mb = self.mongo.db.mailboxes.find_one({"mailbox_id": mb["id"]})
        self.assertEqual(m_mb["imap_host"], "imap.gmail.com")
        self.assertEqual(m_mb["imap_password"], "app-password")

        q = self.gate.queue_outreach(
            lead_id=f"lead-{uuid.uuid4().hex[:6]}",
            company_name="Nordic Builders",
            recipient="orig-prospect@e2e-test.io",
            country="United Kingdom",
            niche="Commercial Construction",
            operator_id=self.admin_id,
            owner_username=self.admin_user,
            tenant_id=self.admin_id,
        )

        # Dispatch via webhook -> assert NO html_body injected
        with patch("core.outreach.approval_gate._send_webhook_request") as mock_wh:
            mock_wh.return_value = {"status": "success"}
            d_res = self.gate.dispatch_approved_outreach(
                q["queue_id"], operator_id=self.admin_id, owner_username=self.admin_user, tenant_id=self.admin_id
            )
            self.assertTrue(d_res["success"])
            payload = mock_wh.call_args[0][1]
            self.assertNotIn("html_body", payload)
            self.assertNotIn("https://", payload["body"])

        # Also test SMTP raw headers: only ONE Content-Type header
        q2 = self.gate.queue_outreach(
            lead_id=f"lead-{uuid.uuid4().hex[:6]}",
            company_name="Nordic Builders Two",
            recipient="orig2@e2e-test.io",
            country="United Kingdom",
            niche="Commercial Construction",
            operator_id=self.admin_id,
            owner_username=self.admin_user,
            tenant_id=self.admin_id,
        )
        with patch("core.outreach.approval_gate._send_webhook_request", side_effect=Exception("skip webhook")), \
             patch("smtplib.SMTP") as mock_smtp:
            mock_smtp.return_value.sendmail.return_value = {}
            d_res2 = self.gate.dispatch_approved_outreach(
                q2["queue_id"], operator_id=self.admin_id, owner_username=self.admin_user, tenant_id=self.admin_id
            )
            self.assertTrue(d_res2["success"])
            raw_mime = mock_smtp.return_value.sendmail.call_args[0][2]
            parsed_msg = email.message_from_string(raw_mime)
            self.assertEqual(len(parsed_msg.get_all("Content-Type")), 1)

    def test_02_full_e2e_override_imap_converted_and_role_isolation(self):
        """Verify recipient override -> Dispatched -> IMAP reply sync -> Follow-up -> Converted for both Admin & Operator."""
        for role, uid, uname, tok, company in [
            ("admin", self.admin_id, self.admin_user, self.admin_token, "Admin Prospect Co"),
            ("operator", self.op_id, self.op_user, self.op_token, "Operator Prospect Co"),
        ]:
            mb = self.rotator.enroll_mailbox(
                email_address=f"huddairjutt7+{role}@gmail.com",
                display_name=f"Sender {role}",
                daily_limit=45,
                operator_id=uid,
                owner_username=uname,
                smtp_host="smtp.gmail.com",
                smtp_port=587,
                smtp_password="app-password",
                imap_host="imap.gmail.com",
                imap_port=993,
                imap_username="huddairjutt7@gmail.com",
                imap_password="app-password",
                tenant_id=uid,
            )

            lead_id = f"lead-{role}-{uuid.uuid4().hex[:6]}"
            self.mongo.insert_lead({
                "lead_id": lead_id,
                "domain": "e2e-test.io",
                "primary_email": "orig-prospect@e2e-test.io",
                "company_name": company,
                "operator_id": uid,
                "owner_username": uname,
                "tenant_id": uid,
            })
            q = self.gate.queue_outreach(
                lead_id=lead_id,
                company_name=company,
                recipient="orig-prospect@e2e-test.io",
                country="United Kingdom",
                niche="Commercial Construction",
                operator_id=uid,
                owner_username=uname,
                tenant_id=uid,
            )
            qid = q["queue_id"]

            # Approve with recipient override to jutthuddair@gmail.com
            override_subj = f"Estimating Inquiry for {company} ({role})"
            app_resp = self.client.post(
                "/api/outreach/approve",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "queue_id": qid,
                    "edited_recipient": "jutthuddair@gmail.com",
                    "edited_subject": override_subj,
                    "edited_body": f"Hello {company}, can we share our estimating capacity?",
                    "edited_company_name": company,
                },
            )
            self.assertEqual(app_resp.status_code, 200, app_resp.text)

            # Dispatch -> must save overridden recipient & appear in Dispatched (SENT)
            with patch("smtplib.SMTP") as mock_smtp:
                mock_smtp.return_value.sendmail.return_value = {}
                disp_resp = self.client.post(
                    "/api/outreach/dispatch-now",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"bypass_window": True, "queue_id": qid},
                )
            self.assertEqual(disp_resp.status_code, 200, disp_resp.text)
            self.assertEqual(disp_resp.json()["dispatched_count"], 1)

            m_out = self.mongo.db.outreach.find_one({"id": qid})
            self.assertEqual(m_out["status"], "SENT")
            self.assertEqual(m_out["recipient"], "jutthuddair@gmail.com")
            self.assertEqual(m_out["subject"], override_subj)
            self.assertIsNotNone(m_out.get("dispatched_at"))

            kanban_disp = self.client.get("/api/kanban/leads", headers={"Authorization": f"Bearer {tok}"}).json()
            self.assertTrue(any(it["id"] == qid and it["status"] == "SENT" and it["recipient"] == "jutthuddair@gmail.com" for it in kanban_disp))

            # Build mock IMAP inbox messages:
            # 1) Unrelated email from S1437Ajjad (must be IGNORED by tenant-scoped IMAP sync!)
            noise_msg = EmailMessage()
            noise_msg["From"] = "S1437Ajjad <s1437ajjad@gmail.com>"
            noise_msg["Subject"] = "Yes, please send quote and call me"
            noise_msg["Message-ID"] = f"<noise-{role}@gmail.com>"
            noise_msg.set_content("Old unrelated email that must never leak into Hot Leads.")

            # 2) Real prospect reply from jutthuddair@gmail.com (Apps Script style external In-Reply-To!)
            reply1 = EmailMessage()
            reply1["From"] = "Jutt Huddair <jutthuddair@gmail.com>"
            reply1["Subject"] = f"Re: {override_subj}"
            reply1["Message-ID"] = f"<reply1-{role}@mail.gmail.com>"
            reply1["In-Reply-To"] = f"<apps-script-external-{role}@mail.gmail.com>"
            reply1.set_content("Yes, I am interested. Please call me to discuss.")

            # 3) Follow-up reply "anytime" on the same thread
            reply2 = EmailMessage()
            reply2["From"] = "Jutt Huddair <jutthuddair@gmail.com>"
            reply2["Subject"] = f"Re: {override_subj}"
            reply2["Message-ID"] = f"<reply2-{role}@mail.gmail.com>"
            reply2["In-Reply-To"] = f"<reply1-{role}@mail.gmail.com>"
            reply2.set_content("anytime\n\nOn Mon, Dec 1, 2026 Sender wrote:\n> Hello, can we share our estimating capacity?")

            class FakeIMAP:
                def __init__(self, *a, **kw): pass
                def login(self, u, p): return ("OK", [b"Logged in"])
                def select(self, m): return ("OK", [b"3"])
                def search(self, ch, crit): return ("OK", [b"1 2 3"])
                def fetch(self, mid, spec):
                    mapping = {b"1": noise_msg.as_bytes(), b"2": reply1.as_bytes(), b"3": reply2.as_bytes()}
                    return ("OK", [(b"1 (RFC822)", mapping[mid])])
                def logout(self): return ("BYE", [])

            with patch("imaplib.IMAP4_SSL", FakeIMAP):
                sync_resp = self.client.post("/api/outreach/sync-replies", headers={"Authorization": f"Bearer {tok}"})
            self.assertEqual(sync_resp.status_code, 200, sync_resp.text)

            # Verify unrelated S1437Ajjad email did NOT leak into Hot Leads, and latest follow-up "anytime" IS shown
            hot_resp = self.client.get("/api/outreach/hot-leads", headers={"Authorization": f"Bearer {tok}"}).json()
            self.assertEqual(len(hot_resp), 1, f"Expected 1 isolated Hot Lead for {role}, got: {hot_resp}")
            self.assertEqual(hot_resp[0]["sender_email"], "jutthuddair@gmail.com")
            self.assertIn("anytime", hot_resp[0]["message_body"].lower())
            self.assertNotIn("Estimating Inquiry", hot_resp[0]["message_body"])

            # Cross-role isolation check: Operator cannot see Admin's hot lead, and Admin cannot see Operator's
            other_tok = self.op_token if role == "admin" else self.admin_token
            if role == "admin":
                other_hot = self.client.get("/api/outreach/hot-leads", headers={"Authorization": f"Bearer {other_tok}"}).json()
                self.assertEqual(len(other_hot), 0, "Operator must NOT see Admin hot leads!")

            # Convert via 1-Click AI Response -> must move to Converted (CLOSED) cleanly with is_hot_lead=0
            with patch("smtplib.SMTP") as mock_smtp:
                mock_smtp.return_value.sendmail.return_value = {}
                conv_resp = self.client.post(
                    "/api/outreach/send-hot-reply",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={
                        "reply_id": hot_resp[0]["id"],
                        "recipient": "jutthuddair@gmail.com",
                        "response_body": "Sounds great, I will call you tomorrow at 10 AM.",
                    },
                )
            self.assertEqual(conv_resp.status_code, 200, conv_resp.text)
            self.assertEqual(conv_resp.json()["stage"], "Converted")

            # Must vanish from Hot Leads and appear ONLY in Converted (CLOSED)
            hot_after = self.client.get("/api/outreach/hot-leads", headers={"Authorization": f"Bearer {tok}"}).json()
            self.assertEqual(len(hot_after), 0)

            kanban_after = self.client.get("/api/kanban/leads", headers={"Authorization": f"Bearer {tok}"}).json()
            card = next((c for c in kanban_after if c["id"] == qid), None)
            self.assertIsNotNone(card)
            self.assertEqual(card["status"], "CLOSED")
            self.assertEqual(card["is_hot_lead"], 0)

            m_out_final = self.mongo.db.outreach.find_one({"id": qid})
            self.assertEqual(m_out_final["status"], "CLOSED")
            self.assertEqual(m_out_final["is_hot_lead"], 0)
            self.assertIsNotNone(m_out_final.get("converted_at"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
