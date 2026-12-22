"""First-person work-session questions must not treat 'iam' as a name.

"on which task iam working on today" captured 'iam' (i-am run together) as
the employee name in _WORK_SESSION_RE and failed with "No matching employee
was found in this workspace for 'iam'". First-person captures resolve to the
signed-in user instead.
"""
from datetime import datetime
from unittest.mock import patch

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase

from rag.services import structured_query

NOW = datetime(2026, 12, 21, 10, 0)


class WorkSessionTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.user_id = ObjectId()
        self.workspace_id = ObjectId()
        self.db.users.insert_one(
            {"_id": self.user_id, "name": "Test User", "workspaceId": self.workspace_id})
        self.db.worksessions.insert_one({
            "user": self.user_id, "workspaceId": self.workspace_id,
            "workDateKey": "2026-12-21",
            "segments": [{"taskTitle": "Fix login bug", "projectName": "Chatbot",
                          "kind": "TASK", "task": "t1"}],
        })

    def ask(self, question, current_user_id=None):
        with (
            patch.object(structured_query.mongo_service, "traced_db", return_value=self.db),
            patch.object(structured_query, "_workspace_now", return_value=NOW),
        ):
            return structured_query._work_session_answer(
                question, current_user_id=current_user_id or str(self.user_id),
                workspace_id=str(self.workspace_id))

    def test_first_person_phrasings_resolve_to_self(self):
        for question in (
            "on which task iam working on today",
            "on which task i am working on today",
            "which task am i working on today",
            "iam working on which task today",
        ):
            result = self.ask(question)
            self.assertIsNotNone(result, question)
            self.assertIn("Fix login bug", result.direct_answer, question)
            self.assertNotIn("No matching employee", result.direct_answer, question)
            self.assertEqual(result.source, "worksessions", question)

    def test_named_person_still_works(self):
        result = self.ask("which task is Test User working on today")
        self.assertIsNotNone(result)
        self.assertIn("Fix login bug", result.direct_answer)

    def test_named_person_previous_week_lists_only_tasks_from_that_week(self):
        vishal_id = ObjectId()
        self.db.users.insert_one(
            {"_id": vishal_id, "name": "Vishal Sharma", "workspaceId": self.workspace_id})
        for date_key, title in (
            ("2026-12-13", "Outside previous week"),
            ("2026-12-14", "Monday task"),
            ("2026-12-20", "Sunday task"),
        ):
            self.db.worksessions.insert_one({
                "user": vishal_id,
                "workspaceId": self.workspace_id,
                "workDateKey": date_key,
                "segments": [{"taskTitle": title, "projectName": "Chatbot", "kind": "TASK"}],
            })

        with (
            patch.object(structured_query.mongo_service, "traced_db", return_value=self.db),
            patch.object(structured_query, "_workspace_now", return_value=NOW),
        ):
            result = structured_query._work_session_answer(
                "Vishal working on which task in previous week",
                is_admin=True,
                workspace_id=str(self.workspace_id),
            )

        self.assertIsNotNone(result)
        self.assertIn("Monday task", result.direct_answer)
        self.assertIn("Sunday task", result.direct_answer)
        self.assertNotIn("Outside previous week", result.direct_answer)

        self.db.worksessions.delete_many({"user": vishal_id})
        with (
            patch.object(structured_query.mongo_service, "traced_db", return_value=self.db),
            patch.object(structured_query, "_workspace_now", return_value=NOW),
        ):
            empty_result = structured_query._work_session_answer(
                "Vishal working on which task in previous week",
                is_admin=True,
                workspace_id=str(self.workspace_id),
            )

        self.assertIsNotNone(empty_result)
        self.assertIn("No work session tasks were recorded", empty_result.direct_answer)
        self.assertIn("2026-12-14 to 2026-12-20", empty_result.direct_answer)

    def test_unknown_named_person_still_reported(self):
        result = self.ask("which task is Zzzunknown working on today")
        self.assertIsNotNone(result)
        self.assertIn("No matching employee was found", result.direct_answer)

    def test_guest_first_person_gets_sign_in(self):
        result = self.ask(
            "on which task iam working on today", current_user_id="guest:abc")
        self.assertIsNotNone(result)
        self.assertEqual(result.source, "auth")
        self.assertIn("sign in", result.direct_answer)
