from datetime import datetime
from unittest.mock import patch

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase, override_settings

from rag.services import nlu, structured_query


class LoggedTimeQueryTests(SimpleTestCase):
    def setUp(self):
        self.user_id = ObjectId()
        self.board_id = ObjectId()
        self.db = mongomock.MongoClient().db
        self.db.users.insert_one({"_id": self.user_id, "name": "Vikas Bhardwaj"})
        self.db.boards.insert_one({"_id": self.board_id, "name": "General Tasks"})
        self.db.cards.insert_one({
            "_id": ObjectId(),
            "title": "Chatbot",
            "board": self.board_id,
            "status": "in-progress",
            "loggedTime": [{
                "user": self.user_id,
                "date": datetime(2026, 11, 16),
                "hours": 6,
                "minutes": 45,
            }],
        })

    def answer(self, question):
        fixed_now = structured_query.timezone.make_aware(datetime(2026, 12, 18))
        effective_question = nlu.understand(question).effective_query
        with (
            patch.object(structured_query.mongo_service, "traced_db", return_value=self.db),
            patch.object(
                structured_query,
                "_users_named_in_workspace",
                return_value=[{"_id": self.user_id, "name": "Vikas Bhardwaj"}],
            ),
            patch.object(
                structured_query,
                "_logged_time_user_names",
                return_value={str(self.user_id): "Vikas Bhardwaj"},
            ),
            patch.object(structured_query.timezone, "now", return_value=fixed_now),
        ):
            return structured_query._logged_time_answer(effective_question, is_admin=True)

    def test_previous_month_wording_does_not_infer_office_as_project(self):
        with_for = self.answer("show logged time of vikas in office for previous month")
        without_for = self.answer("show logged time of vikas in office  previous month")

        self.assertEqual(with_for.total, 1)
        self.assertEqual(with_for.records, without_for.records)
        self.assertEqual(with_for.direct_answer, without_for.direct_answer)
        self.assertIn("6h 45m", with_for.direct_answer)

    def test_log_time_wording_uses_logged_time_handler(self):
        question = "show log time of vikas for previous month"
        effective_question = nlu.understand(question).effective_query

        self.assertEqual(nlu.understand(question).intent, "logged_time")
        self.assertTrue(structured_query.is_logged_time_question(effective_question))
        self.assertTrue(structured_query.wants_logged_time(effective_question))
        with patch.object(structured_query.mongo_service, "traced_db", return_value=self.db):
            self.assertEqual(
                structured_query._logged_time_person_candidate(effective_question),
                "vikas",
            )

        result = self.answer(question)

        self.assertEqual(result.total, 1)
        self.assertIn("6h 45m", result.direct_answer)

    def test_hyphenated_date_filters_to_one_day_and_hides_manual_operation_id(self):
        self.db.cards.update_one(
            {"title": "Chatbot"},
            {"$set": {"loggedTime.0.manualOperationId": "manual-123"}},
        )
        self.db.cards.insert_one({
            "_id": ObjectId(),
            "title": "Another task",
            "board": self.board_id,
            "status": "in-progress",
            "loggedTime": [{
                "user": self.user_id,
                "date": datetime(2026, 11, 17),
                "hours": 2,
                "minutes": 0,
            }],
        })

        result = self.answer("show logged time of vikas for 16-Nov-2026")

        self.assertEqual(result.total, 1)
        self.assertIn("2026-11-16", result.direct_answer)
        self.assertNotIn("2026-11-17", result.direct_answer)
        self.assertNotIn("Manual Operation Id", result.direct_answer)

    def test_explicit_project_filter_is_preserved(self):
        result = self.answer("show logged time of vikas in project office for previous month")

        self.assertEqual(result.total, 0)
        self.assertIn("project 'office'", result.direct_answer)

    def test_existing_office_board_is_still_recognized(self):
        self.db.boards.insert_one({"_id": ObjectId(), "name": "Office"})
        with patch.object(structured_query.mongo_service, "traced_db", return_value=self.db):
            project = structured_query._logged_time_project_candidate(
                "show logged time of vikas in office previous month",
                "Vikas Bhardwaj",
            )

        self.assertEqual(project, "Office")

    def test_personal_leave_balance_resolves_numeric_account_ids(self):
        db = mongomock.MongoClient().db
        db.users.insert_one({"_id": 123, "name": "Vikas Bhardwaj"})
        db.create_collection("leaverequests")
        db.leaveaccrualbuckets.insert_one({
            "user": 123,
            "year": 2026,
            "leaveType": "annual",
            "balance": 2.5,
            "credited": 3,
            "used": 0.5,
            "pending": 0,
            "expired": 0,
        })
        with (
            override_settings(STRUCTURED_QUERIES=True),
            patch.object(structured_query.mongo_service, "traced_db", return_value=db),
        ):
            result = structured_query.try_current_user_work(
                "what is my leave balance in 2026",
                "123",
                user_name="Vikas Bhardwaj",
            )

        self.assertIsNotNone(result)
        self.assertEqual(result.source, "leave-balance")
        self.assertIn("2.5 days remaining", result.direct_answer)
