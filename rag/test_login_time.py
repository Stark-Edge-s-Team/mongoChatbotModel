"""Personal login/check-in time questions must reach attendancedays.

"what is my login time today" used to match neither the attendance pattern
nor work-hours intent, so the bot fell through to a generic
"make your query more specific" clarification. "did I" phrasings also were
not recognised as personal and were denied as another employee's records.
"""
from datetime import datetime
from unittest.mock import patch

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase

from rag.services import structured_query

NOW = datetime(2026, 12, 21, 19, 0)
# Stored UTC 03:42 -> displayed 09:12 AM IST by the existing formatter.
FIRST_CHECK_IN = datetime(2026, 12, 21, 3, 42)


class LoginTimeTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.user_id = ObjectId()
        self.workspace_id = ObjectId()
        self.db.users.insert_one(
            {"_id": self.user_id, "name": "Test User", "workspaceId": self.workspace_id})
        self.db.attendancedays.insert_one({
            "user": self.user_id, "workspaceId": self.workspace_id,
            "workDateKey": "2026-12-21", "presenceState": "PRESENT",
            "workMode": "OFFICE", "firstCheckInAt": FIRST_CHECK_IN,
            "lastCheckOutAt": datetime(2026, 12, 21, 12, 33),
            "workedMinutes": 531, "punctualityState": "ON_TIME",
        })

    def ask(self, question):
        with (
            patch.object(structured_query.mongo_service, "traced_db", return_value=self.db),
            patch.object(structured_query, "_workspace_now", return_value=NOW),
        ):
            return structured_query.try_current_user_work(
                question, user_id=str(self.user_id), workspace_id=str(self.workspace_id))

    def test_login_time_phrasings_match_attendance_pattern(self):
        for question in (
            "what is my login time today",
            "when did I login today",
            "what time did I come to office today",
            "what is my in time today",
            "my login time today",
        ):
            self.assertTrue(
                structured_query._ATTENDANCE_PATTERN.search(question), question)
        # Bare account-login help must not become an attendance query.
        self.assertFalse(
            structured_query._ATTENDANCE_PATTERN.search("how do i login to the portal"))

    def test_login_time_today_answer(self):
        for question in (
            "what is my login time today",
            "when did I login today",
            "what time did I check in today",
        ):
            result = self.ask(question)
            self.assertIsNotNone(result, question)
            self.assertIn("login (first check-in) time on 2026-12-21 was 09:12 AM IST",
                          result.direct_answer, question)
            self.assertNotIn("not authorized", result.direct_answer, question)
            self.assertNotIn("more specific", result.direct_answer, question)

    def test_login_time_without_record_today(self):
        self.db.attendancedays.delete_many({})
        if "attendancedays" not in self.db.list_collection_names():
            self.db.create_collection("attendancedays")
        result = self.ask("what is my login time today")
        self.assertIsNotNone(result)
        self.assertIn("No attendance record was found", result.direct_answer)
