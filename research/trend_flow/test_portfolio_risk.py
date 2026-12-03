import unittest

import pandas as pd

from portfolio_risk import ACTUAL, monthly_scale, policy


class PortfolioRiskTests(unittest.TestCase):
    def test_monthly_filter_changes_only_at_first_trading_day(self):
        days = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-02-02"])
        scale = pd.Series([1.0, 0.7, 0.7], index=days)
        self.assertEqual(monthly_scale(days, scale).tolist(), [1.0, 1.0, 0.7])

    def test_threshold_crossing_at_month_open_is_not_available_for_same_open(self):
        dates = pd.bdate_range("2022-01-01", "2024-03-05")
        prices = pd.DataFrame({"close": 100.0}, index=dates)
        quotes = {s: prices.copy() for group in ACTUAL.values() for s in group}
        quotes["360750"].loc["2024-02-01":, "close"] = 80
        weights = policy(quotes, ACTUAL, "trend200", "2024-02-01", None)["360750"]
        self.assertAlmostEqual(weights.loc["2024-02-01"], .40)
        self.assertAlmostEqual(weights.loc["2024-02-29"], .40)
        self.assertAlmostEqual(weights.loc["2024-03-01"], .28)


if __name__ == "__main__":
    unittest.main()
