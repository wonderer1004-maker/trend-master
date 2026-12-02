"""Run a shared-cash portfolio across Korean and US trading sessions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import numpy as np
import pandas as pd

from fetch_data import END, STUDY_START, get, market_flow, prices
from validate import read, targets, validate_bars

MARKETS = {
    "KR": {"069500": 0.20, "091160": 0.05, "005380": 0.05},
    "US": {"SPY": 0.30, "QQQ": 0.10, "GOOGL": 0.05, "META": 0.05},
}
CORE = {"069500", "SPY"}
CASH_RESERVE = 0.20
MODES = ["static80", "all_trend75", "all_weekly", "core_trend75", "core_weekly"]
PERIODS = {
    "full": (STUDY_START, END),
    "2022_2023": (STUDY_START, "2023-12-31"),
    "2024_2025": ("2024-01-01", "2025-12-31"),
    "2026_ytd": ("2026-01-01", END),
    "2024_2026": ("2024-01-01", END),
}


def download_fx():
    start = pd.Timestamp("2022-01-01", tz="UTC")
    end = pd.Timestamp(END, tz="UTC") + pd.Timedelta(days=1)
    text = get("https://query2.finance.yahoo.com/v8/finance/chart/USDKRW=X", {
        "period1": int(start.timestamp()), "period2": int(end.timestamp()), "interval": "1d",
    })
    data = json.loads(text)["chart"]["result"][0]
    zone = data["meta"]["exchangeTimezoneName"]
    dates = pd.to_datetime(data["timestamp"], unit="s", utc=True).tz_convert(zone)
    dates = dates.tz_localize(None).normalize()
    rates = pd.Series(data["indicators"]["quote"][0]["close"], index=dates, name="close").dropna()
    if data["meta"]["currency"] != "KRW" or (rates <= 0).any():
        raise ValueError("Invalid KRW per USD series")
    return rates[~rates.index.duplicated(keep="last")].sort_index()


def download_inputs(root):
    root.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=10) as pool:
        names = [s for weights in MARKETS.values() for s in weights]
        jobs = {s: pool.submit(prices, s) for s in names}
        jobs["KOSPI"] = pool.submit(market_flow, "KOSPI")
        jobs["fx"] = pool.submit(download_fx)
        for name, job in jobs.items():
            job.result().to_csv(root / f"{name}.csv", index_label="date")


def rates_at_open(rates, days, lag_days):
    latest_allowed = days - pd.Timedelta(days=lag_days)
    known = rates.index.get_indexer(latest_allowed, method="pad")
    if (known < 0).any() or ((days - rates.index[known]).days > 7).any():
        raise ValueError("Missing or stale FX history")
    selected = rates.iloc[known].set_axis(days)
    if selected.isna().any() or (selected <= 0).any():
        raise ValueError("Invalid FX values")
    return selected


def policies(prices_by_symbol, flow):
    output = {m: {} for m in MODES}
    for market, budgets in MARKETS.items():
        for symbol, budget in budgets.items():
            price = prices_by_symbol[symbol]
            calendar = flow if market == "KR" else prices_by_symbol["SPY"]
            validate_bars(price, calendar, symbol)
            weights = targets(price, flow if market == "KR" else None)
            weekly = "market_weekly" if market == "KR" else "volume_weekly"
            output["static80"][symbol] = weights.hold * budget
            output["all_trend75"][symbol] = weights.trend75 * budget
            output["all_weekly"][symbol] = weights[weekly] * budget
            output["core_trend75"][symbol] = output["static80" if symbol in CORE else "all_trend75"][symbol]
            output["core_weekly"][symbol] = output["static80" if symbol in CORE else "all_weekly"][symbol]
    return output


def trade_batch(cash, units, desired, marks, changed, cost, cash_reserve=CASH_RESERVE):
    # Sell first, then allocate any available cash proportionally to intended buys.
    before = cash + sum(units[s] * marks[s] for s in units)
    fees = turnover = 0.0
    deltas = {s: desired[s] * before - units[s] * marks[s] for s in changed}
    for symbol, delta in deltas.items():
        if delta < 0:
            cash -= delta + abs(delta) * cost
            units[symbol] = max(0.0, units[symbol] + delta / marks[symbol])
            turnover += abs(delta)
            fees += abs(delta) * cost
    buys = sum(max(delta, 0) for delta in deltas.values())
    available = max(0.0, cash - cash_reserve * before)
    scale = min(1.0, available / (buys * (1 + cost))) if buys > 0 else 1.0
    for symbol, delta in deltas.items():
        if delta > 0:
            amount = delta * scale
            cash -= amount * (1 + cost)
            units[symbol] += amount / marks[symbol]
            turnover += amount
            fees += amount * cost
    after = cash + sum(units[s] * marks[s] for s in units)
    if min(cash, *units.values()) < -1e-9 or not np.isclose(after, before - fees, rtol=1e-12):
        raise AssertionError("Portfolio cash or value does not reconcile")
    return cash, turnover / before, fees


def simulate(prices_by_symbol, weight, fx, cost_bps, fx_bps, *, markets=MARKETS, cash_reserve=CASH_RESERVE):
    units = dict.fromkeys(weight, 0.0)
    native = dict.fromkeys(weight, 0.0)
    prior = dict.fromkeys(weight)
    month = dict.fromkeys(markets)
    cash, last_nav = 1.0, 1.0
    local_daily = {s: p.loc[weight[s].index].to_dict("index") for s, p in prices_by_symbol.items()}
    weight = {s: w.to_dict() for s, w in weight.items()}
    rows = []
    for day, rate in fx.items():
        conversion = {s: rate if s in markets["US"] else 1.0 for s in units}
        turnover, fees = 0.0, 0.0
        # Each market is marked at its open before orders, then its close. KRX closes before US opens.
        for market, symbols in markets.items():
            if day not in weight[next(iter(symbols))]:
                continue
            wanted = {s: weight[s][day] for s in symbols}
            first_of_month = month[market] != (day.year, day.month)
            month[market] = (day.year, day.month)
            changed = []
            for symbol in symbols:
                bar = local_daily[symbol][day]
                if bar["volume"] > 0:
                    native[symbol] = bar["open"]
                    if first_of_month or prior[symbol] != wanted[symbol]:
                        changed.append(symbol)
                else:
                    native[symbol] = bar["close"]
            if changed:
                marks = {s: native[s] * conversion[s] for s in units}
                cost = (cost_bps + (fx_bps if market == "US" else 0)) / 10_000
                cash, traded, fee = trade_batch(cash, units, wanted, marks, changed, cost, cash_reserve)
                turnover += traded
                fees += fee
                for symbol in changed:
                    prior[symbol] = wanted[symbol]
            for symbol in symbols:
                native[symbol] = local_daily[symbol][day]["close"]
        values = {s: units[s] * native[s] * conversion[s] for s in units}
        nav = cash + sum(values.values())
        rows.append({
            "date": day, "nav": nav, "return": nav / last_nav - 1,
            "cash_weight": cash / nav, "turnover": turnover, "fee": fees,
            "kr_weight": sum(values[s] for s in markets["KR"]) / nav,
            "us_weight": sum(values[s] for s in markets["US"]) / nav,
            **{f"{s}_weight": value / nav for s, value in values.items()},
        })
        last_nav = nav
    return pd.DataFrame(rows).set_index("date")


def performance(run):
    daily = run["return"]
    nav = np.r_[1, (daily + 1).cumprod().to_numpy()]
    years = (run.index[-1] - run.index[0]).days / 365.2425 + 1 / 365.2425
    annual_days = len(run) / years
    return {
        "sessions": len(run), "total_return": nav[-1] - 1, "cagr": nav[-1] ** (1 / years) - 1,
        "mdd": (nav / np.maximum.accumulate(nav) - 1).min(),
        "sharpe": daily.mean() / daily.std() * np.sqrt(annual_days),
        "average_cash": run.cash_weight.mean(), "minimum_cash": run.cash_weight.min(),
        "annual_turnover": run.turnover.sum() / years, "trade_days": (run.turnover > 1e-10).sum(),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.download:
        download_inputs(args.data)
    args.out.mkdir(parents=True, exist_ok=True)
    quotes = {s: read(args.data / f"{s}.csv") for market in MARKETS.values() for s in market}
    signal = policies(quotes, read(args.data / "KOSPI.csv"))
    days = quotes["069500"].index.union(quotes["SPY"].index)
    days = days[(days >= STUDY_START) & (days <= END)]
    rates = read(args.data / "fx.csv").close
    rows = []
    for cost_bps, fx_bps, lag_days in [(10, 10, 2), (20, 20, 2), (30, 30, 2), (10, 10, 3)]:
        fx = rates_at_open(rates, days, lag_days)
        for mode, weight in signal.items():
            run = simulate(quotes, weight, fx, cost_bps, fx_bps)
            for period, (start, end) in PERIODS.items():
                rows.append({"model": mode, "period": period, "cost_bps": cost_bps,
                             "fx_bps": fx_bps, "fx_lag_days": lag_days, **performance(run.loc[start:end])})
            if cost_bps == 10 and lag_days == 2:
                run.round(8).to_csv(args.out / f"{mode}_daily.csv", index_label="date")
    pd.DataFrame(rows).round(8).to_csv(args.out / "summary.csv", index=False)
    print(f"Validated {len(quotes)} assets across {len(days)} portfolio valuation dates and {len(rows)} comparisons.")


if __name__ == "__main__":
    main()
