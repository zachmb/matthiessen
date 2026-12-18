"""Regression checks for positive parenthetical phrases and quarter labels."""
import unittest

from mtc.edgar import press


class ReadingChecks(unittest.TestCase):
    def test_positive_income_with_parenthetical_per_share_amount(self):
        line = "Quarterly net income of $24.8 million ($0.82 per diluted share)."
        self.assertEqual(press.extract_eps(line).value, .82)
        self.assertIsNone(press.verify_quote(line, line, .82))
        self.assertIsNotNone(press.verify_quote(line, line, -.82))

    def test_keep_actual_losses_negative(self):
        for line in ("Quarterly net loss of $15.4 million ($0.67 per diluted share).",
                     "A quarterly net loss of ($0.67) per diluted share.",
                     "Diluted net loss per share of $(0.67) for the third quarter."):
            with self.subTest(line=line):
                self.assertEqual(press.extract_eps(line).value, -.67)
                self.assertIsNotNone(press.verify_quote(line, line, .67))
                self.assertIsNone(press.verify_quote(line, line, -.67))

    def test_cents_and_revenue_do_not_change_each_other(self):
        line = "Quarterly net income was $24.8 million (82 cents per diluted share)."
        self.assertEqual(press.extract_eps(line).value, .82)
        self.assertIsNone(press.verify_quote(line, line, .82))
        self.assertFalse(press._positive_parenthetical("Revenue of $32 million ", " per share)"))

    def test_explicit_negatives_in_a_profit_sentence_remain_negative(self):
        for amount in ["($0.82) per diluted share", "($-0.82 per diluted share)"]:
            line = f"Quarterly net income of $24.8 million {amount}."
            with self.subTest(line=line):
                self.assertEqual(press.extract_eps(line).value, -.82)
                self.assertIsNotNone(press.verify_quote(line, line, .82))

    def test_short_headers_only_compare_financial_columns(self):
        lines = ["2017 | 2018 | 2019", "Q2-19 | Q1-19 | % Change | Q2-18 | % Change",
                 "Diluted EPS | $0.98 | $0.89 | 10.1% | $0.40 | 145%"]
        self.assertEqual(press._current_col(lines, 2, 3), (0, "first"))
        self.assertEqual(press._current_col(lines, 2, 2), (0, "unaligned"))
        self.assertEqual(press.extract_eps("\n".join(lines)).value, .98)
        lines[1] = "Q1-19 | Q2-19 | % Change | Q2-18 | % Change"
        self.assertEqual(press._current_col(lines, 2, 3), (1, "header-col1"))
        lines[1] = "Q4-99 | Q1-00 | Q1-99"
        self.assertEqual(press._current_col(lines, 2, 3), (1, "header-col1"))

    def test_mixed_and_duplicate_headers_are_not_short_quarter_tables(self):
        for line in ("Q2-19 | Q2-19", "Q4-18 | FY18", "Q4-18 | Q3-18 | variance"):
            self.assertEqual(press._quarter_columns(line), [])

    def test_trailing_year_does_not_push_quarter_to_six_month_column(self):
        top = "Six Months Ended June 30, | Three Months Ended June 30, | Last Twelve"
        years = "2015 | 2014 | 2015 | 2014 | Months"
        table = [top, years, "Diluted EPS | $1.67 | $1.43 | $0.85 | $0.77 | $2.79"]
        self.assertEqual(press._current_col(table, 2, 5), (2, "header-col2"))
        self.assertEqual(press.extract_eps("\n".join(table), prior_year_eps=.77).value, .85)
        reverse = "2014 | 2015 | 2014 | 2015 | Months"
        self.assertEqual(press._trailing_year_column(top, reverse, 5), 3)
        first = "Three Months Ended | Nine Months Ended | Trailing 12"
        self.assertEqual(press._trailing_year_column(first, years, 5), 0)
        self.assertIsNone(press._trailing_year_column(top, years, 4))
        self.assertIsNone(press._trailing_year_column(top, years.replace("2015", "2012", 1), 5))
        self.assertIsNone(press._trailing_year_column(top.replace("Three", "Nine"), years, 5))
