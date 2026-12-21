"""Personal taken-leave questions reconcile attendance vs approved leave.

"list all holidays i take this month" must not return the company upcoming
holidays calendar: it lists the caller's present days and approved-leave
days for the month and finds working days (per Leave Policy: excluding
Sundays, non-working Saturdays and gazetted holidays; the 3rd Saturday is
working) with neither attendance nor approved leave.
"""
from datetime import datetime
from unittest.mock import patch

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase

from rag.services import policy_service, structured_query

NOW = datetime(2026, 12, 21, 10, 0)  # Monday, 21 Dec 2026
PRESENT_DAYS = (
    "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07",
    "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11",
)


class MissingAttendanceTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.user_id = ObjectId()
        self.db.users.insert_one({"_id": self.user_id, "name": "Test User"})
        for day in PRESENT_DAYS:
            self.db.attendancedays.insert_one(
                {"user": self.user_id, "workDateKey": day, "presenceState": "PRESENT"})
        self.db.attendancedays.insert_one(
            {"user": self.user_id, "workDateKey": "2026-12-16", "presenceState": "ABSENT"})
        self.db.leaverequests.insert_one({
            "requester": self.user_id, "status": "APPROVED",
            "startDate": datetime(2026, 12, 14), "endDate": datetime(2026, 12, 15),
        })

    def ask(self, question):
        with patch.object(structured_query.mongo_service, "traced_db", return_value=self.db):
            return structured_query._missing_attendance_answer(
                question, current_user_id=str(self.user_id), now=NOW)

    def test_taken_holidays_question_reconciles_attendance_and_leave(self):
        result = self.ask("list all holidays i take this month")
        self.assertIsNotNone(result)
        answer = result.direct_answer
        self.assertIn("Your attendance & leave — December 2026", answer)
        self.assertIn("**Working days (up to today):** 16", answer)
        self.assertIn("**Present:** 9 day(s)", answer)
        self.assertIn("**On approved leave:** 2 day(s)", answer)
        self.assertIn("Mon, 14 Dec 2026", answer)
        self.assertIn("**Missing attendance / leave days:** 4", answer)
        self.assertIn("Wed, 16 Dec 2026 — marked absent, no approved leave", answer)
        self.assertIn("Thu, 17 Dec 2026 — no attendance record and no approved leave", answer)
        # 19 Dec 2026 is the 3rd Saturday: a working day, hence missing here.
        self.assertIn("Sat, 19 Dec 2026 — no attendance record and no approved leave", answer)
        # Sundays / ordinary Saturdays are off, not missing.
        self.assertIn("Sat, 05 Dec 2026 (Holiday (Saturday))", answer)
        self.assertIn("Sun, 06 Dec 2026 (Sunday)", answer)
        self.assertNotIn("05 Dec 2026 — no attendance", answer)
        # Today is pending, Christmas is upcoming: neither counts as missing.
        self.assertIn("Today (Mon, 21 Dec 2026)", answer)
        self.assertIn("Christmas — Fri, 25 Dec 2026", answer)
        self.assertEqual(result.total, 4)

    def test_missing_attendance_phrasing(self):
        result = self.ask("what are my missing attendance days this month?")
        self.assertIsNotNone(result)
        self.assertIn("**Missing attendance / leave days:** 4", result.direct_answer)

    def test_no_missing_days_when_fully_accounted(self):
        self.db.attendancedays.update_one(
            {"workDateKey": "2026-12-16"}, {"$set": {"presenceState": "PRESENT"}})
        for day in ("2026-12-17", "2026-12-18", "2026-12-19"):
            self.db.attendancedays.insert_one(
                {"user": self.user_id, "workDateKey": day, "presenceState": "PRESENT"})
        answer = self.ask("list all holidays i took this month").direct_answer
        self.assertIn("**Missing attendance / leave days:** None", answer)

    def test_requires_sign_in(self):
        result = structured_query._missing_attendance_answer(
            "list all holidays i take this month", current_user_id=None, now=NOW)
        self.assertIsNotNone(result)
        self.assertEqual(result.source, "auth")

    def test_policy_no_longer_claims_personal_taken_questions(self):
        for question in (
            "list all holidays i take this month",
            "which holidays did i take this month",
            "list all leaves i took this month",
        ):
            self.assertEqual(
                policy_service.classify_leave_question(question), "records", question)
            self.assertIsNone(policy_service.answer(question), question)

    def test_company_upcoming_holidays_still_policy(self):
        self.assertEqual(
            policy_service.classify_leave_question(
                "what are the upcoming holidays this month"), "policy")
        result = policy_service.answer(
            "what are the upcoming holidays this month?", today=NOW.date())
        self.assertIn("Upcoming Holidays", result["answer"])

    def test_try_current_user_work_routes_to_reconciliation(self):
        with (
            patch.object(structured_query.mongo_service, "traced_db", return_value=self.db),
            patch.object(structured_query, "_workspace_now", return_value=NOW),
        ):
            result = structured_query.try_current_user_work(
                "list all holidays i take this month", user_id=str(self.user_id))
        self.assertIsNotNone(result)
        self.assertEqual(result.source, "attendancedays")
        self.assertIn("Missing attendance / leave days", result.direct_answer)
