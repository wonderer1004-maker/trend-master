"""Compare unlevered absolute and relative momentum with the V2 baseline."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from portfolio import performance, rates_at_open, simulate
from portfolio_risk import ACTUAL, PROXY, PERIODS, compare_bootstrap, download, policy, read_prices
from validate import read

SYMBOLS = ("SPY", "QQQ", "SCHD", "VXUS", "GLD")
ACTUAL_SYMBOL = {"SPY": "360750", "QQQ": "133690", "SCHD": "458730",
                 "VXUS": "VXUS", "GLD": "411060"}
CORE = {"SPY": .40, "QQQ": .15, "SCHD": .10}
ANCHOR = {"SPY": .30, "QQQ": .10, "SCHD": .10}
SLOT = .075
MODELS = ("v2", "absolute", "static_diverse", "dual", "dual_buffer", "dual_risk", "dual_delayed",
          "dual_buffer2", "dual_buffer4", "dual_buffer_delayed")
BUFFERS = {"dual_buffer": .03, "dual_buffer2": .02, "dual_buffer4": .04, "dual_buffer_delayed": .03}


def signal_inputs(root, fx):
    # All momentum inputs are USD ETF prices translated with already available FX.
    values = {}
    for symbol in SYMBOLS:
        close = read(root / f"{symbol}.csv").close.loc["2015-01-08":]
        values[symbol] = close * rates_at_open(fx, close.index, 2)
    frame = pd.DataFrame(values)
    if frame.isna().any().any():
        raise ValueError("Missing common US prices")
    bond = read(root / "214980.csv").close
    return frame, bond


def month_signal(frame, bond, months, lag):
    deadline = months - pd.Timedelta(days=lag)
    assert (deadline < months).all()
    prices = frame.reindex(deadline, method="ffill").set_axis(months)
    full_months = pd.date_range("2015-01-01", months[-1], freq="MS")
    cut = full_months - pd.Timedelta(days=lag)
    all_px = frame.reindex(cut, method="ffill").set_axis(full_months)
    all_bond = bond.reindex(cut, method="ffill").set_axis(full_months)
    excess = [all_px.pct_change(n, fill_method=None).sub(
              all_bond.pct_change(n, fill_method=None), axis=0).loc[months]
              for n in (3, 6, 12)]
    # The bond started in March 2015, so April 2016 is the first fully warmed month.
    if prices.isna().any().any() or any(part.isna().any().any() for part in excess):
        raise ValueError("Insufficient monthly observations")
    votes = sum(part.gt(0).astype(int) for part in excess)
    strength = sum(excess) / len(excess)
    volatility = frame.pct_change().rolling(63).std().mul(np.sqrt(252))
    risk = volatility.reindex(deadline, method="ffill").set_axis(months)
    return votes, strength, risk


def relative_selection(votes, strength, buffer=0.0):
    """Hold up to two eligible assets, preserving an incumbent within the score buffer."""
    result = pd.DataFrame(0.0, index=votes.index, columns=votes.columns)
    prior = []
    for month, row in strength.iterrows():
        good = row[votes.loc[month].ge(2) & row.gt(0)].sort_values(ascending=False, kind="stable")
        selected = [symbol for symbol in prior if symbol in good.index] if buffer else []
        for challenger in good.index:
            if challenger in selected:
                continue
            if len(selected) < 2:
                selected.append(challenger)
                continue
            weakest = min(selected, key=lambda s: good[s])
            if row[challenger] > row[weakest] + buffer:
                selected.remove(weakest)
                selected.append(challenger)
        prior = selected
        result.loc[month, selected] = SLOT
    return result


def get_core_weights(mode, votes, strength, risk):
    if mode == "absolute":
        scale = votes.replace({0: .50, 1: .65, 2: .85, 3: 1.0})
        return scale.mul(pd.Series(CORE), axis=1).loc[:, list(CORE)]
    if mode == "static_diverse":
        return pd.DataFrame({s: ANCHOR.get(s, 0) + .03 for s in SYMBOLS}, index=votes.index)
    ranking = strength.div(risk.clip(lower=.10)) if mode == "dual_risk" else strength
    flex = relative_selection(votes, ranking, BUFFERS.get(mode, 0.0))
    for symbol, allocation in ANCHOR.items():
        flex[symbol] += allocation
    return flex


def make_weights(quotes, markets, start, base, mode, signal):
    if mode == "v2":
        return base
    months, votes, strength, risk = signal
    scheduled = get_core_weights(mode, votes, strength, risk)
    if scheduled.sum(axis=1).gt(.65 + 1e-12).any():
        raise ValueError("Core weight cap exceeded")
    mapping = ACTUAL_SYMBOL if markets is ACTUAL else {s: s for s in SYMBOLS}
    names = {mapping[s]: s for s in SYMBOLS}
    targets = dict(base)
    for symbol, label in names.items():
        if label not in scheduled:
            continue
        dates = quotes[symbol].loc[start:].index
        targets[symbol] = pd.Series(scheduled[label].reindex(
            dates.to_period("M").to_timestamp()).to_numpy(), index=dates)
    return targets


def run(data, out):
    out.mkdir(parents=True, exist_ok=True)
    fx = read(data / "fx.csv").close
    frame, bond = signal_inputs(data, fx)
    rows, boot = [], []
    rng = np.random.default_rng(127)
    for study, markets in (("actual", ACTUAL), ("proxy", PROXY)):
        start, end = PERIODS[study]["full"]
        quotes = read_prices(data, markets)
        days = quotes["069500"].index.union(quotes["GOOGL"].index)
        days = days[(days >= start) & (days <= end)]
        for market, group in markets.items():
            ref = quotes["069500" if market == "KR" else "GOOGL"].loc[start:end].index
            if any(not quotes[s].loc[start:end].index.equals(ref) for s in group):
                raise ValueError(f"Incomplete {market} calendar")
        rates = rates_at_open(fx, days, 2)
        months = pd.date_range(pd.Timestamp(start).to_period("M").start_time, end, freq="MS")
        signals = {lag: (months, *month_signal(frame, bond, months, lag)) for lag in (2, 5)}
        base = policy(quotes, markets, "v2", start, fx)
        for cost in (10, 20, 30):
            runs = {}
            for mode in MODELS:
                weight = make_weights(quotes, markets, start, base, mode, signals[5 if mode.endswith("delayed") else 2])
                values = simulate(quotes, weight, rates, cost, cost, markets=markets, cash_reserve=.15)
                if not values.cash_weight.add(values.kr_weight).add(values.us_weight).sub(1).abs().lt(1e-9).all():
                    raise AssertionError("Portfolio does not reconcile")
                runs[mode] = values
                for period, (first, last) in PERIODS[study].items():
                    met = performance(values.loc[first:last])
                    rows.append({"study": study, "model": mode, "period": period, "cost_bps": cost,
                                 **met, "calmar": met["cagr"] / -met["mdd"]})
            if cost == 20:
                period = "full" if study == "actual" else "2020_2026"
                lo, hi = PERIODS[study][period]
                benchmark = runs["v2"].loc[lo:hi]
                years = ((benchmark.index[-1] - benchmark.index[0]).days + 1) / 365.2425
                for model in MODELS[1:]:
                    low, high = compare_bootstrap(benchmark, runs[model].loc[lo:hi], years, rng)
                    boot.append({"study": study, "period": period, "model": model,
                                 "annual_log_diff_low": low, "annual_log_diff_high": high})
    pd.DataFrame(rows).round(8).to_csv(out / "quant_summary.csv", index=False)
    pd.DataFrame(boot).round(8).to_csv(out / "quant_bootstrap.csv", index=False)
    print(f"Computed {len(rows)} model, period and cost comparisons.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.download:
        download(args.data)
    run(args.data, args.out)
