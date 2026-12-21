"""Leave Validity (Section 4) answers after the policy reconstruction.

New rule: 2 paid leaves/month (24/year); unused paid leaves carry forward a
maximum of 3 months, then automatically expire; accumulating 6 paid leaves
over 3 months allows requesting all 6 consecutive days, with prior approval
from both the Team Leader (TL) and the Management Team.
"""
from django.test import SimpleTestCase

from rag.services import policy_service

OLD_RULE_PHRASES = (
    "must be used within three (3) months from the date of approval",
    "carry-forward is not permitted",
    "beyond the three-month validity period lapses",
)


class LeaveValidityTests(SimpleTestCase):
    def ask(self, question):
        result = policy_service.answer(question)
        self.assertIsNotNone(result, question)
        return result["answer"]

    def assert_new_rule(self, answer):
        for phrase in OLD_RULE_PHRASES:
            self.assertNotIn(phrase, answer)

    def test_unused_leaves_can_be_carried_forward_up_to_3_months(self):
        answer = self.ask("Can I carry forward my unused paid leaves?")
        self.assertIn("can be carried forward for a maximum of 3 months", answer)
        self.assertIn("automatically expire", answer)
        self.assert_new_rule(answer)

    def test_unused_leave_expires_after_carry_forward_period(self):
        answer = self.ask("Will my unused leaves expire after 3 months?")
        self.assertIn("carried forward for a maximum of 3 months", answer)
        self.assertIn("automatically expire", answer)
        self.assert_new_rule(answer)

    def test_leave_validity_window(self):
        answer = self.ask("Is my leave still valid after three months?")
        self.assertIn("maximum of 3 months", answer)
        self.assertIn("automatically expires", answer)
        self.assert_new_rule(answer)

    def test_accumulated_six_leaves_can_be_requested_together(self):
        answer = self.ask("Can I accumulate 6 leaves over 3 months and take them together?")
        self.assertIn("2 paid leave days per month", answer)
        self.assertIn("6 paid leaves accumulate over 3 months", answer)
        self.assertIn("use all 6 consecutive days at once", answer)
        self.assertIn("Team Leader (TL) and the Management Team", answer)
        self.assert_new_rule(answer)

    def test_monthly_accrual(self):
        answer = self.ask("How many paid leaves do employees get per month?")
        self.assertIn("2 paid leave days per month", answer)
        self.assert_new_rule(answer)

    def test_validity_findings_use_carry_forward_rule(self):
        findings = policy_service._validity_findings([{
            "leaveType": "Casual",
            "startDate": "2026-01-05",
            "endDate": "2026-01-05",
            "status": "approved",
            "approvedAt": "2026-01-01",
        }])
        self.assertEqual(len(findings), 1)
        self.assertIn("carried forward for a maximum of 3 months", findings[0])
        self.assertNotIn("may have lapsed", findings[0])
        self.assertNotIn("Management approved carry-forward", findings[0])
