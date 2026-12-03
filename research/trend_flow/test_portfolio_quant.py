import unittest

import pandas as pd

from portfolio_quant import CORE, SYMBOLS, get_core_weights, month_signal, relative_selection


class QuantPortfolioTests(unittest.TestCase):
    def test_existing_position_retains_slot_inside_buffer(self):
        dates = pd.date_range("2024-01-01", periods=3, freq="MS")
        score = pd.DataFrame([[.15, .12, .10], [.15, .12, .14], [.15, .12, .16]],
                             index=dates, columns=["a", "b", "c"])
        votes = pd.DataFrame(3, index=dates, columns=score.columns)
        selected = relative_selection(votes, score, .03)
        self.assertEqual(selected["b"].tolist(), [.075, .075, 0])
        self.assertEqual(selected["c"].tolist(), [0, 0, .075])

    def test_absolute_failure_overrides_rotation_buffer(self):
        months = pd.date_range("2024-01-01", periods=2, freq="MS")
        score = pd.DataFrame([[.15, .10], [.15, .10]], index=months, columns=["a", "b"])
        votes = pd.DataFrame([[3, 3], [1, 1]], index=months, columns=score.columns)
        result = relative_selection(votes, score, .03)
        self.assertAlmostEqual(result.sum(axis=1).iloc[0], .15)
        self.assertEqual(result.sum(axis=1).iloc[1], 0)

    def test_current_month_price_cannot_change_signal(self):
        days = pd.bdate_range("2015-01-08", "2017-01-06")
        frame = pd.DataFrame({symbol: range(100, 100 + len(days)) for symbol in SYMBOLS}, index=days)
        bond = pd.Series(100.0, index=days)
        months = pd.DatetimeIndex(["2017-01-01"])
        a = month_signal(frame, bond, months, 2)
        frame.loc["2017-01-02":] *= 9
        b = month_signal(frame, bond, months, 2)
        for before, after in zip(a, b):
            pd.testing.assert_frame_equal(before, after)

    def test_absolute_core_cap_and_cash_floor(self):
        month = pd.DatetimeIndex(["2024-01-01"])
        votes = pd.DataFrame(0, index=month, columns=SYMBOLS)
        result = get_core_weights("absolute", votes, votes, votes)
        self.assertAlmostEqual(result.sum(axis=1).iloc[0], sum(CORE.values()) * .5)
        result = get_core_weights("static_diverse", votes, votes, votes)
        self.assertAlmostEqual(result.sum(axis=1).iloc[0], .65)


if __name__ == "__main__":
    unittest.main()
