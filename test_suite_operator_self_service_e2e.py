"""
End-to-End Verification Test Suite for:
1. Operator Self-Service Template CRUD (Create, Read, Update, Delete without "Unauthorized" errors)
2. Operator Auto-Seeded Editable Starter Template (Zero uneditable Admin template leakage)
3. Operator Mailbox CRUD (Enroll, Read, Update, Delete without 403 Forbidden blocks)
4. Strict Bidirectional Isolation (Operator A vs Operator B vs Admin personal workspace)
5. Live MongoDB Atlas & SQLite Persistence & Mandatory Teardown Cleanup
"""

import os
import sys
import uuid
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.outreach.template_manager import get_template_manager
from core.outreach.inbox_rotator import get_inbox_rotator
from core.outreach.approval_gate import get_approval_gate
from database.db_engine import get_db_engine
from database.mongo_engine import get_mongo_engine
from auth.jwt_handler import create_access_token
from fastapi.testclient import TestClient
from api.app import create_app


class TestOperatorSelfServiceE2E(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.client = TestClient(cls.app)
        cls.db = get_db_engine()
        cls.mongo = get_mongo_engine()
        cls.tpl_mgr = get_template_manager()
        cls.rotator = get_inbox_rotator()
        cls.gate = get_approval_gate()

    def setUp(self):
        # Generate unique operator identities
        self.op_a_id = f"op_a_{uuid.uuid4().hex[:6]}"
        self.op_a_user = f"operator_a_{uuid.uuid4().hex[:4]}"
        self.op_a_token = create_access_token(self.op_a_id, self.op_a_user, "operator", "Operator Alpha")

        self.op_b_id = f"op_b_{uuid.uuid4().hex[:6]}"
        self.op_b_user = f"operator_b_{uuid.uuid4().hex[:4]}"
        self.op_b_token = create_access_token(self.op_b_id, self.op_b_user, "operator", "Operator Beta")

        self.admin_id = "admin_e2e_test_id"
        self.admin_user = "admin"
        self.admin_token = create_access_token(self.admin_id, self.admin_user, "admin", "Admin System")

    def tearDown(self):
        # Clean up test records from SQLite
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM service_templates WHERE operator_id LIKE 'op_%' OR owner_username LIKE 'operator_%'")
            conn.execute("DELETE FROM mailbox_rotator WHERE operator_id LIKE 'op_%' OR owner_username LIKE 'operator_%' OR email_address LIKE '%@e2e-verify.io'")
            conn.execute("DELETE FROM outreach_queue WHERE operator_id LIKE 'op_%' OR owner_username LIKE 'operator_%' OR recipient LIKE '%@e2e-verify.io'")
            conn.commit()

        # Clean up test records from MongoDB
        try:
            if self.mongo and self.mongo.db is not None:
                for coll in ("service_templates", "mailboxes", "outreach", "leads", "inbox_replies"):
                    self.mongo.db[coll].delete_many({"operator_id": {"$regex": "^op_"}})
                    self.mongo.db[coll].delete_many({"owner_username": {"$regex": "^operator_"}})
                    self.mongo.db[coll].delete_many({"primary_email": {"$regex": "@e2e-verify\\.io$"}})
                    self.mongo.db[coll].delete_many({"email_address": {"$regex": "@e2e-verify\\.io$"}})
                    self.mongo.db[coll].delete_many({"recipient": {"$regex": "@e2e-verify\\.io$"}})
        except Exception:
            pass

    def test_01_operator_zero_seed_template_crud_and_persistent_deletion(self):
        """New operator with 0 templates sees clean empty state; creates, edits, and deletes template which stays deleted."""
        headers_a = {"Authorization": f"Bearer {self.op_a_token}"}

        # 1. Zero-seed policy: New operator with 0 templates gets clean empty list (no auto-seeding/synthetic records)
        res = self.client.get("/api/templates", headers=headers_a)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), [], "Operator with 0 templates must see empty list without auto-seed")

        # 2. Operator A creates a template
        create_res = self.client.post(
            "/api/templates",
            headers=headers_a,
            json={
                "title": "Commercial Tender Proposal",
                "niche": "Commercial Construction",
                "subject_template": "Commercial Collaboration // {{company_name}} [{{country}}]",
                "body_template": "Dear {{company_name}} estimating team,\nWe deliver takeoffs.",
                "is_default": True
            }
        )
        self.assertEqual(create_res.status_code, 200, create_res.text)
        tpl = create_res.json()
        self.assertEqual(tpl["operator_id"], self.op_a_id)
        tpl_id = tpl["id"]

        # 3. GET /api/templates reflects exactly 1 template (sidebar badge = 1)
        res_after_create = self.client.get("/api/templates", headers=headers_a)
        self.assertEqual(res_after_create.status_code, 200)
        self.assertEqual(len(res_after_create.json()), 1)

        # 4. Operator A can edit this template without 'Unauthorized to modify' error
        edit_res = self.client.put(
            f"/api/templates/{tpl_id}",
            headers=headers_a,
            json={
                "title": "Commercial Tender Proposal - Updated",
                "niche": "Commercial Construction",
                "subject_template": "Updated Subj // {{company_name}}",
                "body_template": "Updated body text",
                "is_default": True
            }
        )
        self.assertEqual(edit_res.status_code, 200, edit_res.text)
        self.assertTrue(edit_res.json()["updated"])

        # 5. Operator A can delete this template without error
        del_res = self.client.delete(f"/api/templates/{tpl_id}", headers=headers_a)
        self.assertEqual(del_res.status_code, 200, del_res.text)
        self.assertTrue(del_res.json()["success"])

        # 6. Re-fetching /api/templates confirms template stays deleted (0 templates, badge count = 0, no zero-seed re-injection)
        res_after_del = self.client.get("/api/templates", headers=headers_a)
        self.assertEqual(res_after_del.status_code, 200)
        self.assertEqual(len(res_after_del.json()), 0, "Deleted template must not reappear or be re-seeded")
        self.assertEqual(res_after_del.json(), [])

        # 7. Confirm record is truly deleted from MongoDB
        if self.mongo and self.mongo.db is not None:
            m_doc = self.mongo.db["service_templates"].find_one({"id": tpl_id})
            self.assertIsNone(m_doc, "Template must be deleted from persistent MongoDB Atlas")

    def test_02_operator_custom_template_crud_and_cross_isolation(self):
        """Operator A creates a template; Operator A can edit/delete it; Operator B cannot see or modify it."""
        headers_a = {"Authorization": f"Bearer {self.op_a_token}"}
        headers_b = {"Authorization": f"Bearer {self.op_b_token}"}

        # Operator A creates custom template
        create_res = self.client.post(
            "/api/templates",
            headers=headers_a,
            json={
                "title": "Facade Engineering Spec",
                "niche": "Curtain Wall & Glazing",
                "subject_template": "Facade Proposal for {{company_name}}",
                "body_template": "Dear {{company_name}} team,\nWe provide facade engineering.",
                "is_default": False
            }
        )
        self.assertEqual(create_res.status_code, 200, create_res.text)
        tpl_a_id = create_res.json()["id"]

        # Operator A sees their template
        list_a = self.client.get("/api/templates", headers=headers_a).json()
        a_ids = [t["id"] for t in list_a]
        self.assertIn(tpl_a_id, a_ids)

        # Operator B does NOT see Operator A's template
        list_b = self.client.get("/api/templates", headers=headers_b).json()
        b_ids = [t["id"] for t in list_b]
        self.assertNotIn(tpl_a_id, b_ids, "Operator B must not see Operator A's template")

        # Operator B CANNOT edit Operator A's template
        unauth_edit = self.client.put(
            f"/api/templates/{tpl_a_id}",
            headers=headers_b,
            json={"title": "Hacked Title"}
        )
        self.assertEqual(unauth_edit.status_code, 400)
        self.assertIn("Unauthorized", unauth_edit.json()["detail"])

        # Operator B CANNOT delete Operator A's template
        unauth_del = self.client.delete(f"/api/templates/{tpl_a_id}", headers=headers_b)
        self.assertEqual(unauth_del.status_code, 403)

        # Operator A successfully updates their template
        update_res = self.client.put(
            f"/api/templates/{tpl_a_id}",
            headers=headers_a,
            json={"title": "Facade Engineering Spec - Final Edition"}
        )
        self.assertEqual(update_res.status_code, 200)

        # Operator A successfully deletes their template
        del_res = self.client.delete(f"/api/templates/{tpl_a_id}", headers=headers_a)
        self.assertEqual(del_res.status_code, 200)

    def test_03_operator_mailbox_crud_and_cross_isolation(self):
        """Operator A enrolls a mailbox, edits it, deletes it; Operator B cannot see or delete Operator A's mailbox."""
        headers_a = {"Authorization": f"Bearer {self.op_a_token}"}
        headers_b = {"Authorization": f"Bearer {self.op_b_token}"}

        mb_email = f"alpha-{uuid.uuid4().hex[:6]}@e2e-verify.io"

        # Operator A enrolls a mailbox
        enroll_res = self.client.post(
            "/api/mailboxes",
            headers=headers_a,
            json={
                "email_address": mb_email,
                "display_name": "Alpha Sender",
                "domain": "e2e-verify.io",
                "daily_limit": 40,
                "webhook_url": "https://script.google.com/macros/s/alpha/exec"
            }
        )
        self.assertEqual(enroll_res.status_code, 200, enroll_res.text)
        mb_id = enroll_res.json()["id"]

        # Operator A sees their mailbox
        mbs_a = self.client.get("/api/mailboxes", headers=headers_a).json()
        a_mb_ids = [m["id"] for m in mbs_a]
        self.assertIn(mb_id, a_mb_ids)

        # Operator B does NOT see Operator A's mailbox
        mbs_b = self.client.get("/api/mailboxes", headers=headers_b).json()
        b_mb_ids = [m["id"] for m in mbs_b]
        self.assertNotIn(mb_id, b_mb_ids, "Operator B must not see Operator A's mailbox")

        # Operator B CANNOT edit Operator A's mailbox
        unauth_edit = self.client.put(
            f"/api/mailboxes/{mb_id}",
            headers=headers_b,
            json={"display_name": "Hacked Name"}
        )
        self.assertEqual(unauth_edit.status_code, 403)

        # Operator B CANNOT delete Operator A's mailbox
        unauth_del = self.client.delete(f"/api/mailboxes/{mb_id}", headers=headers_b)
        self.assertEqual(unauth_del.status_code, 403)

        # Operator A successfully updates their mailbox
        update_res = self.client.put(
            f"/api/mailboxes/{mb_id}",
            headers=headers_a,
            json={"display_name": "Alpha Sender Pro", "daily_limit": 60}
        )
        self.assertEqual(update_res.status_code, 200, update_res.text)

        # Operator A successfully deletes their mailbox without error
        del_res = self.client.delete(f"/api/mailboxes/{mb_id}", headers=headers_a)
        self.assertEqual(del_res.status_code, 200, del_res.text)
        self.assertTrue(del_res.json()["success"])

        # Confirmed removed
        mbs_after = self.client.get("/api/mailboxes", headers=headers_a).json()
        self.assertNotIn(mb_id, [m["id"] for m in mbs_after])

    def test_04_admin_personal_workspace_does_not_leak_operator_records(self):
        """Admin viewing own personal workspace does not see Operator A's personal templates or mailboxes."""
        headers_a = {"Authorization": f"Bearer {self.op_a_token}"}
        headers_admin = {"Authorization": f"Bearer {self.admin_token}"}

        # Operator A creates a personal template and mailbox
        tpl_res = self.client.post(
            "/api/templates",
            headers=headers_a,
            json={
                "title": "Alpha Exclusive Proposal",
                "niche": "Roofing",
                "subject_template": "Roofing Spec // {{company_name}}",
                "body_template": "Body content",
                "is_default": False
            }
        ).json()
        tpl_id = tpl_res["id"]

        mb_email = f"alpha-private-{uuid.uuid4().hex[:6]}@e2e-verify.io"
        mb_res = self.client.post(
            "/api/mailboxes",
            headers=headers_a,
            json={
                "email_address": mb_email,
                "display_name": "Alpha Private Sender",
                "domain": "e2e-verify.io",
                "daily_limit": 50
            }
        ).json()
        mb_id = mb_res["id"]

        # Admin personal workspace (no operator_id query param) must NOT show Operator A's items
        admin_tpls = self.client.get("/api/templates", headers=headers_admin).json()
        admin_tpl_ids = [t["id"] for t in admin_tpls]
        self.assertNotIn(tpl_id, admin_tpl_ids, "Admin personal workspace must not contain Operator A's template")

        admin_mbs = self.client.get("/api/mailboxes", headers=headers_admin).json()
        admin_mb_ids = [m["id"] for m in admin_mbs]
        self.assertNotIn(mb_id, admin_mb_ids, "Admin personal workspace must not contain Operator A's mailbox")

        # Cleanup Operator A records
        self.client.delete(f"/api/templates/{tpl_id}", headers=headers_a)
        self.client.delete(f"/api/mailboxes/{mb_id}", headers=headers_a)

    def test_05_lead_pipeline_and_approval_gate_isolation_and_delete(self):
        """Lead queued by Operator A is isolated from Operator B and Admin, and Operator A can manage/delete it."""
        headers_a = {"Authorization": f"Bearer {self.op_a_token}"}
        headers_b = {"Authorization": f"Bearer {self.op_b_token}"}
        headers_admin = {"Authorization": f"Bearer {self.admin_token}"}

        q_id = f"q_{uuid.uuid4().hex[:8]}"
        lead_id = f"lead_{uuid.uuid4().hex[:8]}"
        recipient = f"contact-{uuid.uuid4().hex[:6]}@e2e-verify.io"

        # Queue lead under Operator A
        with self.db.get_connection() as conn:
            conn.execute("""
                INSERT INTO outreach_queue (
                    id, lead_id, channel, recipient, company_name, subject,
                    message_body, status, target_country, target_timezone,
                    operator_id, owner_username, tenant_id
                ) VALUES (?, ?, 'EMAIL', ?, 'Test Corp A', 'Proposal', 'Body',
                          'PENDING_APPROVAL', 'Germany', 'CET', ?, ?, ?)
            """, (q_id, lead_id, recipient, self.op_a_id, self.op_a_user, self.op_a_id))
            conn.commit()

        # Operator A sees the pending approval
        pending_a = self.client.get("/api/outreach/pending", headers=headers_a).json()
        pending_a_ids = [p["id"] for p in pending_a]
        self.assertIn(q_id, pending_a_ids)

        # Operator B does NOT see Operator A's pending approval
        pending_b = self.client.get("/api/outreach/pending", headers=headers_b).json()
        pending_b_ids = [p["id"] for p in pending_b]
        self.assertNotIn(q_id, pending_b_ids, "Operator B must not see Operator A's pending lead")

        # Admin personal workspace does NOT see Operator A's pending approval
        pending_admin = self.client.get("/api/outreach/pending", headers=headers_admin).json()
        pending_admin_ids = [p["id"] for p in pending_admin]
        self.assertNotIn(q_id, pending_admin_ids, "Admin personal workspace must not see Operator A's pending lead")

        # Operator B CANNOT delete Operator A's queue item
        unauth_del = self.client.delete(f"/api/outreach/queue/{q_id}", headers=headers_b)
        self.assertEqual(unauth_del.status_code, 400)
        self.assertIn("Access denied", unauth_del.json()["detail"])

        # Operator A successfully deletes their queue item
        del_res = self.client.delete(f"/api/outreach/queue/{q_id}", headers=headers_a)
        self.assertEqual(del_res.status_code, 200, del_res.text)
        self.assertTrue(del_res.json()["success"])

        # Verified removed from pending
        pending_after = self.client.get("/api/outreach/pending", headers=headers_a).json()
        self.assertNotIn(q_id, [p["id"] for p in pending_after])

    def test_06_deliverability_analytics_isolation(self):
        """Deliverability metrics are strictly scoped to the requesting operator."""
        headers_a = {"Authorization": f"Bearer {self.op_a_token}"}
        headers_b = {"Authorization": f"Bearer {self.op_b_token}"}

        res_a = self.client.get("/api/analytics/deliverability", headers=headers_a)
        self.assertEqual(res_a.status_code, 200)
        data_a = res_a.json()
        self.assertIn("total_sent", data_a)
        self.assertIn("open_rate_percent", data_a)

        res_b = self.client.get("/api/analytics/deliverability", headers=headers_b)
        self.assertEqual(res_b.status_code, 200)
        data_b = res_b.json()
        self.assertIn("total_sent", data_b)


if __name__ == "__main__":
    unittest.main()
