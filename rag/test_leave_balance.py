from types import SimpleNamespace
from unittest.mock import patch

import mongomock
from bson import ObjectId
from django.test import SimpleTestCase

from rag.services import nlu, rag_service, structured_query
from rag.services.authorization_service import AccessScope


class LeaveBalanceTests(SimpleTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.workspace_id = ObjectId()
        self.other_workspace_id = ObjectId()
        self.vikas_id = ObjectId()
        self.colleague_id = ObjectId()
        self.full_day_leave_id = ObjectId()
        self.short_leave_id = ObjectId()
        self.db.users.insert_many([
            {
                "_id": self.vikas_id,
                "name": "Vikas Bhardwaj",
                "lastActiveWorkspace": self.workspace_id,
            },
            {
                "_id": self.colleague_id,
                "name": "Other Employee",
                "lastActiveWorkspace": self.workspace_id,
            },
        ])
        self.db.leavetypes.insert_many([
            {"_id": self.full_day_leave_id, "name": "Full Day Leave"},
            {"_id": self.short_leave_id, "name": "Short Leave"},
        ])
        self.db.create_collection("leaverequests")
        self.db.leaveaccrualbuckets.insert_many([
            {
                "user": self.vikas_id,
                "workspaceId": self.workspace_id,
                "leaveType": self.full_day_leave_id,
                "period": "2026-10",
                "sourceType": "JOINING_CREDIT",
                "status": "active",
                "creditedAmount": 1.58,
                "consumedAmount": 0,
                "debitedAmount": 0,
                "reservedAmount": 0,
                "expiredAmount": 0,
            },
            {
                "user": self.vikas_id,
                "leaveType": self.full_day_leave_id,
                "period": "2026-11",
                "sourceType": "MONTHLY_ACCRUAL",
                "status": "active",
                "creditedAmount": 2,
                "consumedAmount": 0,
                "debitedAmount": 0,
                "reservedAmount": 0,
                "expiredAmount": 0,
            },
            {
                "user": self.vikas_id,
                "workspaceId": self.workspace_id,
                "leaveType": self.short_leave_id,
                "period": "2026-10",
                "sourceType": "JOINING_CREDIT",
                "status": "expired",
                "creditedAmount": 0.79,
                "consumedAmount": 0,
                "debitedAmount": 0,
                "reservedAmount": 0,
                "expiredAmount": 0.79,
            },
            {
                "user": self.vikas_id,
                "leaveType": self.short_leave_id,
                "period": "2026-11",
                "sourceType": "MONTHLY_ACCRUAL",
                "status": "active",
                "creditedAmount": 1,
                "consumedAmount": 0,
                "debitedAmount": 0,
                "reservedAmount": 0,
                "expiredAmount": 0,
            },
            {
                "user": self.vikas_id,
                "workspaceId": self.other_workspace_id,
                "leaveType": self.full_day_leave_id,
                "period": "2026-10",
                "creditedAmount": 99,
                "consumedAmount": 0,
                "debitedAmount": 0,
                "reservedAmount": 0,
                "expiredAmount": 0,
            },
            {
                "user": self.colleague_id,
                "leaveType": self.full_day_leave_id,
                "period": "2026-10",
                "creditedAmount": 4,
                "consumedAmount": 0,
                "debitedAmount": 0,
                "reservedAmount": 0,
                "expiredAmount": 0,
            },
        ])

    def answer(self, question, current_user_id, user_name):
        structured_query._name_ids.clear()
        with patch.object(structured_query.mongo_service, "traced_db", return_value=self.db):
            return structured_query._leave_requests_answer(
                question,
                current_user_id=str(current_user_id),
                user_name=user_name,
                workspace_id=str(self.workspace_id),
                is_admin=False,
            )

    def test_personal_and_named_balance_use_workspace_linked_buckets(self):
        personal = self.answer(
            "what is my leave balance in 2026",
            self.vikas_id,
            "Vikas Bhardwaj",
        )
        named = self.answer(
            "what is Vikas Bhardwaj leave balance in 2026",
            self.vikas_id,
            "Vikas Bhardwaj",
        )

        self.assertTrue(structured_query.is_leave_balance_question("what is my leave balance"))
        self.assertEqual(personal.source, "leave-balance")
        self.assertEqual(named.source, "leave-balance")
        self.assertEqual(personal.total, 4)
        self.assertEqual(named.total, 4)
        self.assertIn("Full Day Leave: 3.58 days remaining", personal.direct_answer)
        self.assertIn("Short Leave: 1 days remaining", personal.direct_answer)
        self.assertIn("Full Day Leave: 3.58 days remaining", named.direct_answer)
        self.assertNotIn("99", personal.direct_answer)

    def test_named_balance_cannot_expose_another_employee(self):
        result = self.answer(
            "what is Other Employee leave balance in 2026",
            self.vikas_id,
            "Vikas Bhardwaj",
        )

        self.assertEqual(result.source, "auth")
        self.assertIn("not authorized", result.direct_answer.lower())

    def ask_through_rag(self, question, exact_result):
        scope = AccessScope(
            user_id=str(self.vikas_id),
            is_admin=False,
            embedding_ids=frozenset(),
            cache_key="vikas:employee",
            chat_owner_id="vikas:account",
            workspace_id=str(self.workspace_id),
            user_name="Vikas Bhardwaj",
        )

        def exact_answer(original_question, exact_result, history, **kwargs):
            return {
                "question": original_question,
                "answer": exact_result.direct_answer,
                "sources": [],
                "cached": False,
            }

        with (
            patch.object(rag_service.policy_service, "answer", return_value=None),
            patch.object(rag_service.mem0_memory, "search", return_value=""),
            patch.object(
                rag_service,
                "_nlu_understand",
                return_value=nlu.ParsedQuery(
                    original=question,
                    normalized=question,
                    corrected=question,
                    canonical=question,
                    intent="leave",
                ),
            ),
            patch.object(rag_service.structured_query, "try_current_user_work", return_value=None),
            patch.object(
                rag_service.structured_query,
                "try_structured",
                return_value=exact_result,
            ) as exact_lookup,
            patch.object(rag_service.vector_index, "current_version", return_value="test"),
            patch.object(rag_service, "_exact_answer", side_effect=exact_answer),
            patch.object(rag_service, "_remember"),
            patch.object(
                rag_service.retrieval,
                "search",
                side_effect=AssertionError("leave balances must not use semantic search"),
            ),
        ):
            result = rag_service._ask_impl(
                question,
                user_id=scope.user_id,
                history=[],
                resolved_scope=scope,
            )

        return result, exact_lookup

    def test_named_balance_routes_to_exact_records_before_semantic_search(self):
        result, exact_lookup = self.ask_through_rag(
            "what is Vikas Bhardwaj leave balance in 2026",
            SimpleNamespace(
                collection="leaveaccrualbuckets",
                direct_answer="Your leave quota balance for 2026:\n- General Leave: 2.5 days remaining",
            ),
        )

        exact_lookup.assert_called_once()
        self.assertIn("2.5 days remaining", result["answer"])

    def test_missing_exact_balance_does_not_fall_back_to_semantic_search(self):
        result, exact_lookup = self.ask_through_rag(
            "what is Vikas Bhardwaj leave balance in 2026",
            None,
        )

        exact_lookup.assert_called_once()
        self.assertIn("verified leave balance", result["answer"])
