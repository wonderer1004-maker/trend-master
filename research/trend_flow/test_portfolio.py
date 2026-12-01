import unittest

import pandas as pd

from portfolio import CASH_RESERVE, MARKETS, rates_at_open, simulate, trade_batch


class PortfolioTests(unittest.TestCase):
    def test_cash_reserve_and_cost_reconcile(self):
        units = {"a": 0.0, "b": 0.0}
        cash, turnover, fees = trade_batch(
            1.0, units, {"a": 0.5, "b": 0.3}, {"a": 10, "b": 20}, ["a", "b"], 0.002,
        )
        self.assertAlmostEqual(cash, CASH_RESERVE)
        self.assertAlmostEqual(units["a"] * 10 / (units["b"] * 20), 5 / 3)
        self.assertAlmostEqual(turnover * 0.002, fees)
        self.assertAlmostEqual(cash + units["a"] * 10 + units["b"] * 20, 1.0 - fees)

    def test_open_fx_uses_only_lagged_observations(self):
        rates = pd.Series([1300, 1350, 2000], index=pd.to_datetime([
            "2024-02-05", "2024-02-07", "2024-02-08",
        ]))
        selected = rates_at_open(rates, pd.to_datetime(["2024-02-08", "2024-02-09"]), 2)
        self.assertEqual(selected.tolist(), [1300, 1350])

    def test_kr_only_holiday_preserves_us_units(self):
        days = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
        quotes, targets = {}, {}
        for market, weights in MARKETS.items():
            local_days = days if market == "KR" else days[[0, 2]]
            for symbol, budget in weights.items():
                quotes[symbol] = pd.DataFrame(
                    {"open": 100.0, "close": 100.0, "volume": 1000}, index=local_days,
                )
                targets[symbol] = pd.Series(budget, index=local_days)
        fx = pd.Series([1300, 1300, 1300], index=days)
        result = simulate(quotes, targets, fx, 10, 10)
        self.assertEqual(result.turnover.iloc[1:].tolist(), [0.0, 0.0])
        self.assertAlmostEqual(result.nav.iloc[0], result.nav.iloc[-1])


if __name__ == "__main__":
    unittest.main()
