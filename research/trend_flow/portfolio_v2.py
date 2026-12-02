"""Compare a 65% core / 10% short bond / up to 10% tactical portfolio."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from fetch_data import END, market_flow, prices
from portfolio import download_fx, performance, rates_at_open, simulate
from validate import read, targets

START = "2024-01-02"
MARKETS = {
    "KR": {"360750": 0.40, "133690": 0.15, "458730": 0.10, "214980": 0.10,
           "069500": 0.04, "005380": 0.03},
    "US": {"GOOGL": 0.03},
}
TACTICAL = {"069500": "market_weekly", "005380": "market_weekly", "GOOGL": "volume_weekly"}
METHODS = ["core_only", "static85", "tactical75", "tactical_weekly"]
PERIODS = {
    "full": (START, END), "2024_2025": (START, "2025-12-31"), "2026_ytd": ("2026-01-01", END),
}


def inputs(root):
    root.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = {s: pool.submit(prices, s) for market in MARKETS.values() for s in market}
        jobs.update(flow=pool.submit(market_flow, "KOSPI"), fx=pool.submit(download_fx))
        for name, job in jobs.items():
            job.result().to_csv(root / f"{name}.csv", index_label="date")


def signals(quotes, flow):
    models = {m: {} for m in METHODS}
    kr_index = quotes["069500"].loc[START:END].index
    if not kr_index.equals(flow.loc[START:END].index):
        raise ValueError("Missing KOSPI data")
    for market, budgets in MARKETS.items():
        for symbol, budget in budgets.items():
            bars = quotes[symbol]
            section = bars.loc[START:END]
            if market == "KR" and not section.index.equals(kr_index):
                raise ValueError(f"Missing Korean price dates: {symbol}")
            if section.empty or section.isna().any().any() or (section[["open", "close"]] <= 0).any().any():
                raise ValueError(f"Invalid prices: {symbol}")
            base = pd.Series(budget, index=section.index)
            models["static85"][symbol] = base
            if symbol in TACTICAL:
                weight = targets(bars, flow if market == "KR" else None).loc[START:END]
                models["core_only"][symbol] = base * 0
                models["tactical75"][symbol] = budget * weight.trend75
                models["tactical_weekly"][symbol] = budget * weight[TACTICAL[symbol]]
            else:
                for model in ["core_only", "tactical75", "tactical_weekly"]:
                    models[model][symbol] = base
    return models


def run(root, output):
    quotes = {s: read(root / f"{s}.csv") for market in MARKETS.values() for s in market}
    flow, fx = read(root / "flow.csv"), read(root / "fx.csv").close
    days = quotes["069500"].index.union(quotes["GOOGL"].index)
    days = days[(days >= START) & (days <= END)]
    lagged = rates_at_open(fx, days, 2)
    rows = []
    for cost in (10, 20, 30):
        for model, weights in signals(quotes, flow).items():
            result = simulate(quotes, weights, lagged, cost, cost, markets=MARKETS, cash_reserve=0.15)
            if not (result.cash_weight + result.kr_weight + result.us_weight).sub(1).abs().lt(1e-9).all():
                raise AssertionError("Currency and position weights must reconcile")
            for period, (start, end) in PERIODS.items():
                rows.append({"model": model, "period": period, "cost_bps": cost, "fx_bps": cost,
                             **performance(result.loc[start:end])})
    table = pd.DataFrame(rows).round(8)
    if len(table) != len(METHODS) * len(PERIODS) * 3:
        raise AssertionError("Incomplete comparison table")
    table.to_csv(output, index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.download:
        inputs(args.data)
    run(args.data, args.output)
