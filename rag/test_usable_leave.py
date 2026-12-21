"""'How many paid leaves can I take this month?' is a balance question.

It must not be hijacked by the missing-attendance reconciler ("leaves I can
take"), and the balance answer must state the paid days usable in the month:
remaining accrual-bucket balance, credits expiring at month-end under the
3-month carry-forward rule, approved leave already taken, missing days,
and remaining working days.
"""
from datetime import datetime
from unittest.mock import patch

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase

from rag.services import structured_query

NOW = datetime(2026, 12, 21, 10, 0)  # Monday, 21 Dec 2026
QUESTION = "how many paid leaves i can take this month"


class UsableLeaveTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.user_id = ObjectId()
        self.workspace_id = ObjectId()
        leave_type_id = ObjectId()
        self.db.users.insert_one(
            {"_id": self.user_id, "name": "Test User", "workspaceId": self.workspace_id})
        self.db.leavetypes.insert_one({"_id": leave_type_id, "name": "General Leave"})

        def bucket(period, credited, consumed=0, expired=0, status="active"):
            self.db.leaveaccrualbuckets.insert_one({
                "user": self.user_id, "workspaceId": self.workspace_id,
                "leaveType": leave_type_id, "period": period,
                "creditedAmount": credited, "consumedAmount": consumed,
                "debitedAmount": 0, "reservedAmount": 0,
                "expiredAmount": expired, "status": status,
            })

        bucket("2026-09", 2)                # expires 31 Dec 2026 (carry-forward)
        bucket("2026-10", 2, consumed=1)    # 1 remaining, expires Jan 2027
        bucket("2026-11", 2)                # expires Feb 2027
        bucket("2026-12", 2)                # expires Mar 2027
        bucket("2026-06", 2, expired=2, status="expired")
        self.db.leaverequests.insert_one({
            "requester": self.user_id, "workspaceId": self.workspace_id,
            "status": "APPROVED",
            "startDate": datetime(2026, 12, 14), "endDate": datetime(2026, 12, 15),
        })
        for day in ("2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07",
                    "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11",
                    "2026-12-14", "2026-12-15", "2026-12-17", "2026-12-18",
                    "2026-12-19", "2026-12-21"):
            self.db.attendancedays.insert_one({
                "user": self.user_id, "workspaceId": self.workspace_id,
                "workDateKey": day, "presenceState": "PRESENT",
            })

    def ask(self, question=QUESTION):
        structured_query._name_ids.clear()
        with (
            patch.object(structured_query.mongo_service, "traced_db", return_value=self.db),
            patch.object(structured_query, "_workspace_now", return_value=NOW),
        ):
            return structured_query._leave_requests_answer(
                question, current_user_id=str(self.user_id),
                workspace_id=str(self.workspace_id), is_admin=False)

    def test_usable_question_is_a_balance_question(self):
        self.assertTrue(structured_query.is_leave_balance_question(QUESTION))
        self.assertTrue(structured_query._is_usable_leave_question(QUESTION))

    def test_missing_handler_does_not_hijack_usable_question(self):
        with patch.object(structured_query.mongo_service, "traced_db", return_value=self.db):
            result = structured_query._missing_attendance_answer(
                QUESTION, current_user_id=str(self.user_id),
                workspace_id=str(self.workspace_id), now=NOW)
        self.assertIsNone(result)

    def test_usable_this_month_answer(self):
        result = self.ask()
        self.assertIsNotNone(result)
        self.assertEqual(result.source, "leave-balance")
        answer = result.direct_answer
        self.assertIn("Total available: 7 days.", answer)
        self.assertIn(
            "You have 7 paid leave day(s) you can take in December 2026", answer)
        # Sep 2026 credit (2 days) expires at the end of December.
        self.assertIn("Expiring at the end of December 2026", answer)
        self.assertIn("credited Sep 2026 expires 31 Dec 2026", answer)
        self.assertIn("Approved leave already taken in December 2026: 2 day(s)", answer)
        self.assertIn(
            "Missing attendance days this month: 2 day(s) — "
            "Tue, 01 Dec 2026, Wed, 16 Dec 2026", answer)
        self.assertIn("Working days remaining in December 2026 (including today): 8", answer)
        self.assertIn("at least 6 days accumulated", answer)
        self.assertIn("up to 3 days needs Team Leader approval", answer)
