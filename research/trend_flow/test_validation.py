import unittest

import numpy as np
import pandas as pd

from validate import market_score, simulate, targets


class ValidationTests(unittest.TestCase):
    def test_flow_uses_previous_close_and_weekly_weight_is_locked(self):
        dates = pd.bdate_range("2021-01-01", "2026-11-30")
        level = np.arange(100, len(dates) + 100, dtype=float)
        bars = pd.DataFrame({"close": level, "open": level, "volume": 100}, index=dates)
        flow = pd.DataFrame({"foreign": 1.0, "institution": 1.0}, index=dates)
        changed = flow.copy()
        day = pd.Timestamp("2024-01-08")
        changed.loc[day, :] = -100
        a, b = targets(bars, flow), targets(bars, changed)
        pd.testing.assert_frame_equal(a.loc[:day], b.loc[:day])
        self.assertEqual(b.loc["2024-01-09", "market_daily"], 0.5)
        self.assertEqual(b.loc["2024-01-09", "market_weekly"], 1.0)
        self.assertEqual(b.loc["2024-01-15", "market_weekly"], 0.5)
        self.assertEqual(a.loc["2024-01-15", "market_fixed_calibrated"],
                         b.loc["2024-01-15", "market_fixed_calibrated"])

    def test_market_score_requires_twenty_complete_sessions(self):
        data = pd.DataFrame({"foreign": [1.0] * 21, "institution": [-1.0] * 21})
        score = market_score(data)
        self.assertTrue(score.iloc[:19].isna().all())
        self.assertEqual(score.iloc[-1], 2)
        data.loc[10, "foreign"] = np.nan
        self.assertTrue(market_score(data).isna().all())

    def test_fees_and_suspension(self):
        bars = pd.DataFrame({"open": [10.0, 10.0, 12.0], "close": [10.0, 12.0, 12.0],
                             "volume": [0, 100, 100]})
        result = simulate(bars, pd.Series([1.0, 1.0, 0.0]), 0.001)
        self.assertAlmostEqual((1 + result.ret).prod(), 1.2 / 1.001 * 0.999)
        self.assertEqual(result.weight.round(8).tolist(), [0.0, 1.0, 0.0])


if __name__ == "__main__":
    unittest.main()
