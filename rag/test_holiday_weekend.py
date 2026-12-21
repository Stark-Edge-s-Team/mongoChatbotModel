"""Holiday & weekend handler: upcoming lists, specific-date checks, 3rd Saturday.

Expected values are derived from the "Gazetted Holidays in 2026" table and the
Working Saturday Clarification in knowledge/policies/stark_edge_leave_policy.md.
"""
from datetime import date

from django.test import SimpleTestCase

from rag.services import policy_service


class HolidayWeekendTests(SimpleTestCase):
    def ask(self, question, today):
        result = policy_service.answer(question, today=today)
        self.assertIsNotNone(result, question)
        return result["answer"]

    # ------------------------------------------------------------ routing
    def test_holiday_weekend_questions_route_to_policy(self):
        for question in (
            "what are the upcoming holidays",
            "any holidays this month?",
            "Is 25 December 2026 a holiday?",
            "Is 19 September 2026 a working day?",
            "Is next Saturday a working day?",
            "Is tomorrow a holiday?",
            "which Saturday is the working Saturday this month?",
        ):
            self.assertEqual(
                policy_service.classify_leave_question(question), "policy", question)

    # ------------------------------------------------------------ upcoming
    def test_upcoming_holidays_and_gazetted_saturday_precedence(self):
        # Fri 14 Aug 2026: Independence Day (Sat 15 Aug) is BOTH a gazetted
        # holiday AND the 3rd Saturday; the gazetted holiday must win.
        answer = self.ask("what are the upcoming holidays?", date(2026, 8, 14))
        self.assertIn("Independence Day", answer)
        self.assertIn("Saturday – Gazetted holiday (Independence Day, Full)", answer)
        self.assertIn("takes precedence over the working-Saturday rule", answer)
        self.assertIn("Sunday – Holiday (Sunday)", answer)
        self.assertIn("third Saturday of every month is a working day", answer)

    def test_upcoming_this_month_with_working_saturday(self):
        # Fri 18 Sep 2026: no September gazetted holidays; Sat 19 Sep is the
        # 3rd Saturday and therefore a working day.
        answer = self.ask("any upcoming holidays this month?", date(2026, 9, 18))
        self.assertIn("No gazetted holidays in September 2026", answer)
        self.assertIn("19 Sep 2026, Saturday – Working Saturday (3rd Saturday)", answer)
        self.assertIn("20 Sep 2026, Sunday – Holiday (Sunday)", answer)

    def test_no_holidays_remaining_in_year(self):
        answer = self.ask("when is the next holiday?", date(2026, 12, 26))
        self.assertIn("No gazetted holidays remain in 2026", answer)

    def test_working_saturday_question_names_the_date(self):
        answer = self.ask(
            "which Saturday is the working Saturday this month?", date(2026, 9, 18))
        self.assertIn("Working Saturday this month: Sat, 19 Sep 2026", answer)

    # ------------------------------------------------------- specific date
    def test_specific_gazetted_holiday(self):
        answer = self.ask("Is 25 December 2026 a holiday?", date(2026, 9, 1))
        self.assertIn("Yes", answer)
        self.assertIn("Christmas", answer)
        self.assertIn("Friday, 25 Dec 2026", answer)

    def test_specific_half_day_holiday(self):
        answer = self.ask("Is 20 October 2026 a holiday?", date(2026, 9, 1))
        self.assertIn("Dussehra", answer)
        self.assertIn("Half Day", answer)

    def test_specific_third_saturday_is_working(self):
        answer = self.ask("Is 19 September 2026 a holiday?", date(2026, 9, 1))
        self.assertIn("No", answer)
        self.assertIn("Working Saturday (the third Saturday", answer)

    def test_specific_other_saturday_is_holiday(self):
        answer = self.ask("Is 12 September 2026 a holiday?", date(2026, 9, 1))
        self.assertIn("Yes", answer)
        self.assertIn("Holiday (Saturday)", answer)

    def test_specific_sunday_is_weekend_holiday(self):
        answer = self.ask("Is 20 September 2026 a working day?", date(2026, 9, 1))
        self.assertIn("Yes", answer)
        self.assertIn("Sunday", answer)
        self.assertIn("weekend holiday", answer)

    def test_specific_weekday_is_working_day(self):
        answer = self.ask("Is 21 September 2026 a holiday?", date(2026, 9, 1))
        self.assertIn("No", answer)
        self.assertIn("Monday", answer)
        self.assertIn("working day", answer)

    def test_specific_gazetted_third_saturday_still_holiday(self):
        answer = self.ask("Is 15 August 2026 a working day?", date(2026, 8, 1))
        self.assertIn("Independence Day", answer)
        self.assertIn("takes precedence", answer)

    def test_specific_relative_dates(self):
        answer = self.ask("Is tomorrow a holiday?", date(2026, 12, 24))
        self.assertIn("Christmas", answer)
        answer = self.ask("Is next Saturday a working day?", date(2026, 9, 18))
        self.assertIn("19 Sep 2026", answer)
        self.assertIn("Working Saturday", answer)
        answer = self.ask("Is the third Saturday a working day?", date(2026, 9, 1))
        self.assertIn("19 Sep 2026", answer)

    def test_specific_hyphenated_date_third_saturday(self):
        # Regression: "19-dec" used to resolve to None and fall through to the
        # Long Weekend & Holiday Clubbing section. 19 Dec 2026 is the third
        # Saturday of December, i.e. a working day.
        for question in (
            "is there holiday of 19-dec",
            "Is 19-dec a holiday?",
            "Is 19-dec-2026 a holiday?",
            "Is dec-19 a holiday?",
            "Is 19/Dec/2026 a holiday?",
            "Is 19Dec a holiday?",
        ):
            answer = self.ask(question, date(2026, 12, 21))
            self.assertIn("19 Dec 2026", answer, question)
            self.assertIn("Working Saturday (the third Saturday", answer, question)
            self.assertNotIn("Long Weekend & Holiday Clubbing", answer, question)

    def test_bare_month_year_is_not_a_specific_date(self):
        answer = self.ask("holidays in december 2026", date(2026, 9, 1))
        self.assertIn("lists 8 gazetted holidays in 2026", answer)
        self.assertIn("Christmas", answer)

    def test_specific_date_outside_policy_year_is_not_invented(self):
        answer = self.ask("Is 25 December 2027 a holiday?", date(2026, 9, 1))
        self.assertNotIn("Christmas", answer)
        self.assertIn("lists gazetted holidays for 2026 only", answer)
        self.assertIn("contact HR", answer)

    # ------------------------------------------------------------- regressions
    def test_named_holiday_still_answered(self):
        answer = self.ask("Is Diwali a holiday?", date(2026, 9, 1))
        self.assertIn("Diwali", answer)
        self.assertIn("8-Nov", answer)

    def test_weekday_list_not_swallowed_by_specific_date(self):
        answer = self.ask("which holidays fall on a Saturday?", date(2026, 9, 1))
        self.assertIn("fall on a Saturday", answer)
        self.assertIn("Independence Day", answer)

    def test_third_saturday_helpers(self):
        year, rows = policy_service.parse_holidays()
        holidays = policy_service._holiday_dates(rows)
        self.assertEqual(year, 2026)
        self.assertTrue(policy_service._is_third_saturday(date(2026, 9, 19)))
        self.assertFalse(policy_service._is_third_saturday(date(2026, 9, 12)))
        # 3rd Saturday is a working day unless gazetted (15 Aug 2026).
        self.assertFalse(policy_service._is_non_working_day(
            date(2026, 9, 19), holidays, year))
        self.assertTrue(policy_service._is_non_working_day(
            date(2026, 9, 12), holidays, year))
        self.assertTrue(policy_service._is_non_working_day(
            date(2026, 8, 15), holidays, year))
        self.assertTrue(policy_service._is_non_working_day(
            date(2026, 9, 20), holidays, year))
