"""
Targeted Verification Test Suite for:
1. Short & Single-Word Positive Reply Detection ("yes", "y", "i am interested", "sure", "let's talk", etc.)
2. Quoted Thread Stripping & Unsubscribe Bypass Protection
3. Multi-Lead Thread Matching & Deduplication for Same Recipient (e.g., nusreensajjad@gmail.com)
4. Approval Gate Pending Count Sync (excluding dispatched/sent/authorized leads)
5. Zero DB Artifact Teardown Guarantee
"""

import os
import sys
import uuid
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.outreach.reply_listener import get_reply_listener, ReplyClassifier
from core.outreach.approval_gate import get_approval_gate
from database.db_engine import get_db_engine
from database.mongo_engine import get_mongo_engine


class TestTargetReplyAndApprovalSync(unittest.TestCase):

    def setUp(self):
        self.db = get_db_engine()
        self.listener = get_reply_listener()
        self.gate = get_approval_gate()
        self.mongo = get_mongo_engine()
        self.test_prefix = f"target-test-{uuid.uuid4().hex[:6]}"

    def tearDown(self):
        # 1. Clean up SQLite test records
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM outreach_queue WHERE recipient LIKE '%@target-verify.io' OR operator_id LIKE 'target_%'")
            conn.execute("DELETE FROM vault_leads WHERE primary_email LIKE '%@target-verify.io' OR operator_id LIKE 'target_%'")
            conn.execute("DELETE FROM inbox_replies WHERE sender_email LIKE '%@target-verify.io' OR operator_id LIKE 'target_%'")
            conn.commit()

        # 2. Clean up MongoDB test records if mongo is connected
        try:
            if self.mongo and self.mongo.db is not None:
                for coll in ("leads", "outreach", "inbox_replies", "mailboxes"):
                    self.mongo.db[coll].delete_many({"primary_email": {"$regex": "@target-verify\\.io$"}})
                    self.mongo.db[coll].delete_many({"recipient_email": {"$regex": "@target-verify\\.io$"}})
                    self.mongo.db[coll].delete_many({"sender_email": {"$regex": "@target-verify\\.io$"}})
                    self.mongo.db[coll].delete_many({"operator_id": {"$regex": "^target_"}})
        except Exception:
            pass

    def test_01_short_and_single_word_positive_replies(self):
        """Verify that single-word and short affirmations are accurately classified as positive/hot leads."""
        positive_samples = [
            "yes",
            "y",
            "yes please",
            "i am interested",
            "yes i am interested",
            "yes, i would be interested",
            "interested",
            "sure",
            "let's talk",
            "send pricing",
            "please send info",
            "call me tomorrow",
            "can you send tender documents?",
        ]

        for sample in positive_samples:
            classification, is_hot = ReplyClassifier.classify(
                subject="Re: Commercial Facade Estimation",
                body=sample
            )
            self.assertEqual(
                classification, "INTERESTED",
                f"Failed for sample '{sample}': got {classification}"
            )
            self.assertTrue(
                is_hot,
                f"is_hot should be True for sample '{sample}'"
            )

    def test_02_quoted_thread_stripping_and_unsubscribe_bypass(self):
        """Verify quoted thread text and unsubscribe footers in thread history do not trigger false UNSUBSCRIBE."""
        body_with_quote_and_footer = (
            "Yes, I would be interested. Let's schedule a call.\n\n"
            "On Mon, Nov 23, 2026 at 10:15 AM H.Huddair wrote:\n"
            "> Hi there,\n"
            "> We provide commercial facade estimations and engineering services.\n"
            "> To opt-out from future communications, reply 'STOP' or unsubscribe here."
        )

        cleaned = ReplyClassifier.clean_incoming_inquiry_body(body_with_quote_and_footer)
        self.assertNotIn("opt-out", cleaned.lower())
        self.assertNotIn("unsubscribe here", cleaned.lower())
        self.assertIn("yes, i would be interested", cleaned.lower())

        classification, is_hot = ReplyClassifier.classify(
            subject="Re: Estimation Services",
            body=body_with_quote_and_footer
        )
        self.assertEqual(classification, "INTERESTED")
        self.assertTrue(is_hot)

    def test_03_multi_lead_matching_for_same_recipient(self):
        """Verify that multiple leads for the same email (e.g. nusreensajjad@gmail.com) match distinct queue items."""
        op_id = f"target_op_{uuid.uuid4().hex[:6]}"
        owner = "target_owner"
        recipient = f"nusreen-{uuid.uuid4().hex[:4]}@target-verify.io"

        lead1_id = f"lead1-{uuid.uuid4().hex[:6]}"
        lead2_id = f"lead2-{uuid.uuid4().hex[:6]}"
        q1_id = f"q1-{uuid.uuid4().hex[:6]}"
        q2_id = f"q2-{uuid.uuid4().hex[:6]}"

        subject1 = "Commercial Facade Engineering Proposal"
        subject2 = "Structural Steel Detailing Packages"

        # Insert 2 distinct dispatched leads for the same recipient
        with self.db.get_connection() as conn:
            conn.execute("""
                INSERT INTO outreach_queue (
                    id, lead_id, recipient, company_name, subject, message_body,
                    status, target_country, target_timezone, operator_id, owner_username, sent_at
                ) VALUES (?, ?, ?, 'Facade Systems', ?, 'Body 1', 'SENT', 'UK', 'GMT', ?, ?, '2026-11-20 10:00:00')
            """, (q1_id, lead1_id, recipient, subject1, op_id, owner))

            conn.execute("""
                INSERT INTO outreach_queue (
                    id, lead_id, recipient, company_name, subject, message_body,
                    status, target_country, target_timezone, operator_id, owner_username, sent_at
                ) VALUES (?, ?, ?, 'Steel Dynamics', ?, 'Body 2', 'SENT', 'UK', 'GMT', ?, ?, '2026-11-21 14:00:00')
            """, (q2_id, lead2_id, recipient, subject2, op_id, owner))
            conn.commit()

        # Simulate reply to Lead 1
        msg1_id = f"<{uuid.uuid4().hex}@mail.com>"
        res1 = self.listener.process_incoming_reply(
            sender_email=recipient,
            subject=f"Re: {subject1}",
            body="Yes, we are interested in the facade engineering proposal.",
            message_id=msg1_id,
            operator_id=op_id,
            owner_username=owner
        )
        self.assertEqual(res1["matched_queue_id"], q1_id)
        self.assertEqual(res1["matched_lead_id"], lead1_id)
        self.assertTrue(res1["is_hot_lead"])

        # Simulate reply to Lead 2
        msg2_id = f"<{uuid.uuid4().hex}@mail.com>"
        res2 = self.listener.process_incoming_reply(
            sender_email=recipient,
            subject=f"Re: {subject2}",
            body="Sure, send the steel detailing pricing.",
            message_id=msg2_id,
            operator_id=op_id,
            owner_username=owner
        )
        self.assertEqual(res2["matched_queue_id"], q2_id)
        self.assertEqual(res2["matched_lead_id"], lead2_id)
        self.assertTrue(res2["is_hot_lead"])

        # Confirm BOTH replies exist in inbox_replies and did not overwrite each other
        with self.db.get_connection() as conn:
            replies = conn.execute(
                "SELECT id, lead_id, subject FROM inbox_replies WHERE sender_email = ? ORDER BY id ASC",
                (recipient,)
            ).fetchall()
            self.assertEqual(len(replies), 2, "Both replies must be recorded for distinct leads")
            lead_ids = {r["lead_id"] for r in replies}
            self.assertIn(lead1_id, lead_ids)
            self.assertIn(lead2_id, lead_ids)

        # Confirm get_hot_lead_alerts returns both hot leads
        alerts = self.listener.get_hot_lead_alerts(operator_id=op_id, owner_username=owner)
        matching_alerts = [a for a in alerts if a.get("sender_email") == recipient or a.get("recipient") == recipient]
        self.assertEqual(len(matching_alerts), 2)

    def test_04_approval_gate_pending_count_sync_excluding_dispatched(self):
        """Verify that dispatched/sent leads are excluded from get_pending_approvals, dropping count accurately."""
        op_id = f"target_op_{uuid.uuid4().hex[:6]}"
        owner = "target_owner"

        # Create 5 pending leads
        queue_ids = []
        with self.db.get_connection() as conn:
            for i in range(5):
                qid = f"pending_q_{i}_{uuid.uuid4().hex[:6]}"
                queue_ids.append(qid)
                conn.execute("""
                    INSERT INTO outreach_queue (
                        id, lead_id, recipient, company_name, subject, message_body,
                        status, target_country, target_timezone, operator_id, owner_username
                    ) VALUES (?, ?, ?, 'Pending Corp', 'Pending Subj', 'Body', 'PENDING_APPROVAL', 'Germany', 'CET', ?, ?)
                """, (qid, f"lead_{i}", f"lead_{i}@target-verify.io", op_id, owner))
            conn.commit()

        # Initial pending approvals should be exactly 5
        pending_initial = self.gate.get_pending_approvals(operator_id=op_id, owner_username=owner)
        self.assertEqual(len(pending_initial), 5)

        # Dispatch 2 of the 5 leads
        with self.db.get_connection() as conn:
            for qid in queue_ids[:2]:
                conn.execute("UPDATE outreach_queue SET status = 'SENT', sent_at = CURRENT_TIMESTAMP WHERE id = ?", (qid,))
            conn.commit()

        # Live pending approvals must now be exactly 3 (2 dispatched leads excluded)
        pending_after = self.gate.get_pending_approvals(operator_id=op_id, owner_username=owner)
        self.assertEqual(len(pending_after), 3)
        remaining_ids = {item["id"] for item in pending_after}
        for qid in queue_ids[:2]:
            self.assertNotIn(qid, remaining_ids, f"Dispatched lead {qid} must not be in pending queue")
        for qid in queue_ids[2:]:
            self.assertIn(qid, remaining_ids, f"Pending lead {qid} must remain in pending queue")


if __name__ == "__main__":
    unittest.main()
