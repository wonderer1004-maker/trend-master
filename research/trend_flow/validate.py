"""Compare trend and flow overlays without placing orders."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from fetch_data import END, MARKET_FLOW, STUDY_START, UNIVERSE

PERIODS = {
    "full": (STUDY_START, END),
    "2022_2023": (STUDY_START, "2023-12-31"),
    "2024_2025": ("2024-01-01", "2025-12-31"),
    "2026_ytd": ("2026-01-01", END),
    "2024_2026": ("2024-01-01", END),
}
WEIGHTS = {0: 0.50, 1: 0.65, 2: 0.85, 3: 1.00}


def read(path):
    bars = pd.read_csv(path, index_col="date", parse_dates=True)
    if bars.index.has_duplicates or not bars.index.is_monotonic_increasing:
        raise ValueError(f"Duplicate or unordered dates in {path}")
    return bars


def market_score(flow):
    return sum((column > 0).astype(int) for column in (
        flow.foreign.rolling(5).sum(), flow.foreign.rolling(20).sum(),
        flow.institution.rolling(20).sum(),
    )).where(flow.foreign.rolling(20).count().eq(20) &
             flow.institution.rolling(20).count().eq(20))


def volume_score(price):
    signed_volume = np.sign(price.close.diff()) * price.volume
    vwap20 = (price.close * price.volume).rolling(20).sum() / price.volume.rolling(20).sum()
    score = sum((item > 0).astype(int) for item in (
        signed_volume.rolling(5).sum(), signed_volume.rolling(20).sum(), price.close - vwap20,
    ))
    return score.where(signed_volume.rolling(20).count().eq(20) & vwap20.notna())


def targets(price, flow=None):
    ma200 = price.close.rolling(200).mean()
    trend = ((price.close > ma200) & (price.close.rolling(60).mean() > ma200)).shift(1)
    weight = pd.DataFrame({"hold": 1.0, "trend100": trend.astype(float),
                           "trend75": trend.astype(float) * 0.75}, index=price.index)
    scores = {"volume": volume_score(price)}
    if flow is not None:
        scores["market"] = market_score(flow.reindex(price.index))
    weeks = price.index.to_period("W-FRI")
    first_session = np.r_[True, weeks[1:] != weeks[:-1]]
    for name, score in scores.items():
        daily = score.map(WEIGHTS).shift(1)
        weekly = daily.loc[first_session].reindex(price.index, method="ffill")
        weight[f"{name}_daily"] = daily.where(trend.eq(True), 0.0)
        weight[f"{name}_weekly"] = weekly.where(trend.eq(True), 0.0)
        if daily.loc[STUDY_START:END].isna().any() or weekly.loc[STUDY_START:END].isna().any():
            raise ValueError(f"Incomplete daily or weekly signal coverage: {name}")
        # Use only the early period to set a fixed-breadth exposure control.
        calibration = weekly.loc[STUDY_START:"2023-12-31"]
        active = trend.loc[calibration.index].eq(True)
        fixed = calibration[active].mean() if active.any() else 0.75
        weight[f"{name}_fixed_calibrated"] = trend.astype(float) * fixed
    if ma200.shift(1).loc[STUDY_START:END].isna().any():
        raise ValueError("Insufficient price warm-up")
    return weight.loc[STUDY_START:END]


def simulate(bars, weight, cost):
    cash, units, previous_weight, last_nav = 1.0, 0.0, None, 1.0
    rows = []
    for open_price, close_price, target, volume in zip(bars.open, bars.close, weight, bars.volume):
        if volume == 0:
            open_price = close_price
        before = cash + units * open_price
        turnover = 0.0
        if target != previous_weight and volume > 0:
            delta = target * before - units * open_price
            trade = delta / (1 + np.sign(delta) * target * cost)
            fee = abs(trade) * cost
            cash -= trade + fee
            units += trade / open_price
            turnover = abs(trade) / before
            previous_weight = target
            if min(cash, units) < -1e-9:
                raise AssertionError("Portfolio reconciliation failed")
        open_nav = cash + units * open_price
        close_nav = cash + units * close_price
        rows.append((close_nav / last_nav - 1, turnover, units * open_price / open_nav))
        last_nav = close_nav
    return pd.DataFrame(rows, columns=["ret", "turnover", "weight"], index=bars.index)


def metrics(frame):
    ret = frame.ret
    nav = np.r_[1, (1 + ret).cumprod()]
    years = len(ret) / 252
    cagr = nav[-1] ** (1 / years) - 1
    mdd = (nav / np.maximum.accumulate(nav) - 1).min()
    return {
        "sessions": len(ret), "total_return": nav[-1] - 1, "cagr": cagr, "mdd": mdd,
        "sharpe": ret.mean() / ret.std() * np.sqrt(252) if ret.std() > 0 else np.nan,
        "calmar": cagr / -mdd if mdd < 0 else np.nan,
        "ann_turnover": frame.turnover.sum() / years, "average_weight": frame.weight.mean(),
        "trade_days": (frame.turnover > 1e-10).sum(),
    }


def validate_bars(price, calendar, symbol):
    if not price.loc[STUDY_START:END].index.equals(calendar.loc[STUDY_START:END].index):
        raise ValueError(f"Missing or unexpected trading dates: {symbol}")
    bad_open = (price.open <= 0) & price.volume.gt(0)
    if price.isna().any().any() or (price.close <= 0).any() or bad_open.any() or (price.volume < 0).any():
        raise ValueError(f"Invalid bar values: {symbol}")
    if ((price.close / price.close.shift(1) - 1).abs() > 0.55).any():
        raise ValueError(f"Possible unadjusted split or severe gap: {symbol}")


def compare(metrics_table):
    keys = ["symbol", "period", "cost_bps"]
    fixed = metrics_table[metrics_table.model == "trend75"][keys + ["cagr", "mdd"]]
    fixed = fixed.rename(columns={"cagr": "fixed_cagr", "mdd": "fixed_mdd"})
    overlays = metrics_table[metrics_table.model.isin(["volume_weekly", "market_weekly"])]
    out = overlays.merge(fixed, on=keys, validate="many_to_one")
    out["cagr_delta"] = out.cagr - out.fixed_cagr
    out["mdd_improvement"] = out.mdd - out.fixed_mdd
    out["both_improved"] = (out.cagr_delta > 0) & (out.mdd_improvement > 0)
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    flows = {key: read(args.data / f"{key}.csv") for key in ["KOSPI", "KOSDAQ"]}
    all_bars = {s: read(args.data / f"{s}.csv") for group in UNIVERSE.values() for s in group}
    if not flows["KOSPI"].index.equals(flows["KOSDAQ"].index):
        raise ValueError("KRX market calendars differ")
    records = []
    for group, symbols in UNIVERSE.items():
        for symbol, name in symbols.items():
            bars = all_bars[symbol]
            validate_bars(bars, flows["KOSPI"] if symbol.isdigit() else all_bars["SPY"], symbol)
            weight = targets(bars, flows.get(MARKET_FLOW.get(symbol)))
            traded = bars.loc[weight.index]
            for bps in (10, 20, 30):
                for model in weight:
                    run = simulate(traded, weight[model], bps / 10_000)
                    for period, (start, end) in PERIODS.items():
                        if period == "2022_2023" and model.endswith("_fixed_calibrated"):
                            continue
                        records.append({
                            "group": group, "symbol": symbol, "name": name, "period": period,
                            "model": model, "cost_bps": bps, **metrics(run.loc[start:end]),
                        })
    table = pd.DataFrame(records)
    table.to_csv(args.out / "metrics.csv", index=False, float_format="%.8f")
    compare(table).to_csv(args.out / "weekly_vs_fixed.csv", index=False, float_format="%.8f")
    print(f"Verified {len(all_bars)} assets and wrote {len(table)} model-period-cost rows.")


if __name__ == "__main__":
    main()
