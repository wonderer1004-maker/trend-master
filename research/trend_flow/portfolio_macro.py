"""Joint macro / market-flow rules with delayed observations and matched controls."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from macro_inputs import download_extra
from portfolio import performance, rates_at_open, simulate
from portfolio_risk import ACTUAL, PROXY, TACTICAL, PERIODS, compare_bootstrap, download, read_prices
from validate import market_score, read, volume_score

MODES = ("v2", "macro", "flow", "joint", "joint_tactical", "matched_cash", "joint_strict", "joint_delayed")
CORE = {"360750", "133690", "458730", "SPY", "QQQ", "SCHD"}
FLOW_MULTIPLIER = {0: 0.50, 1: 0.65, 2: 0.85, 3: 1.00}


def risk_flags(rates, vix, hyg, shy, fx):
    rate_change = rates.diff(20).abs()
    rate_vol = rates.diff().rolling(20).std()
    credit_change = (hyg / shy).pct_change(20)
    fx_change = fx.pct_change(20)
    fx_vol = fx.pct_change(fill_method=None).rolling(20).std() * np.sqrt(252)
    return pd.DataFrame({
        "rate": ((rate_change >= 0.40) | (rate_vol >= 0.075)).where(rate_change.notna() & rate_vol.notna()),
        "vix": (vix >= 25).where(vix.notna()),
        "credit": (credit_change <= -0.02).where(credit_change.notna()),
        "fx": ((fx_change >= 0.03) | (fx_vol >= 0.12)).where(fx_change.notna() & fx_vol.notna()),
    })


def available(data, days, lag, max_gap=7):
    seen = data.dropna()
    cutoffs = days - pd.Timedelta(days=lag)
    indices = seen.index.get_indexer(cutoffs, method="pad")
    if (indices < 0).any() or ((days - seen.index[indices]).days > lag + max_gap).any():
        raise ValueError(f"Missing/stale observations for {data.name}")
    return seen.iloc[indices].set_axis(days)


def weekly(values):
    weeks = values.index.to_period("W-FRI")
    first = np.r_[True, weeks[1:] != weeks[:-1]]
    return values.loc[first].reindex(values.index, method="ffill")


def core_scale(stress, demand, mode):
    if mode == "macro":
        return pd.Series(np.where(stress, 0.85, 1.0), index=stress.index)
    if mode in {"joint", "joint_strict", "joint_delayed"}:
        return pd.Series(np.select([stress & demand.le(1), stress & demand.eq(2)],
                                   [0.70, 0.85], default=1.0), index=stress.index)
    return pd.Series(1.0, index=stress.index)


def tactical_scale(stress, demand, mode):
    if mode in {"flow", "joint", "joint_tactical", "joint_strict", "joint_delayed"}:
        weight = demand.map(FLOW_MULTIPLIER)
        if mode == "flow":
            return weight
        return weight.where(~stress, weight.clip(upper=0.50))
    if mode == "macro":
        return pd.Series(np.where(stress, 0.50, 0.75), index=stress.index)
    return pd.Series(0.75, index=stress.index)


def make_policy(quotes, markets, flags, korean_flow, spy_flow, mode, start, matched_core=1.0):
    out = {}
    for market, group in markets.items():
        for symbol, budget in group.items():
            if budget == 0:
                continue
            full_bars = quotes[symbol]
            dates = full_bars.loc[start:].index
            lag = 4 if mode == "joint_delayed" else 2
            risk = pd.concat([available(flags[col], dates, lag) for col in flags], axis=1)
            stress = weekly(risk.sum(axis=1)).ge(3 if mode == "joint_strict" else 2)
            if symbol in CORE:
                demand = weekly(available(spy_flow, dates, lag))
                scale = core_scale(stress, demand, mode)
                if mode == "matched_cash":
                    scale *= matched_core
            elif symbol in TACTICAL:
                raw_demand = korean_flow if market == "KR" else volume_score(full_bars)
                demand = weekly(available(raw_demand, dates, lag if mode == "joint_delayed" else 1,
                                          max_gap=14 if market == "KR" else 7))
                scale = tactical_scale(stress, demand, mode)
                close = full_bars.close
                long = close.rolling(200).mean()
                trend = (close > long) & (close.rolling(60).mean() > long)
                scale *= trend.shift(1, fill_value=False).reindex(dates)
            else:
                scale = pd.Series(1.0, index=dates)
            out[symbol] = scale * budget
    return out


def active_markets(markets):
    return {market: {s: w for s, w in symbols.items() if w > 0} for market, symbols in markets.items()}


def calibrate(flags, spy_flow, spy_days):
    dates = spy_days[(spy_days >= "2016-04-01") & (spy_days <= "2019-12-31")]
    stress = weekly(pd.concat([available(flags[col], dates, 2) for col in flags], axis=1).sum(axis=1)).ge(2)
    demand = weekly(available(spy_flow, dates, 2))
    return core_scale(stress, demand, "joint").mean()


def run(data, out):
    out.mkdir(parents=True, exist_ok=True)
    tnx = read(data / "^TNX.csv").close.dropna().rename("rate")
    if not tnx.loc["2016":].between(0.10, 20).all():
        raise ValueError("Unexpected 10-year yield units")
    fx = read(data / "fx.csv").close
    flags = risk_flags(tnx, read(data / "^VIX.csv").close,
                       read(data / "HYG.csv").close, read(data / "SHY.csv").close, fx)
    spy = read(data / "SPY.csv")
    spy_flow = volume_score(spy).rename("SPY signed volume")
    raw_flow = read(data / "flow_long.csv")
    kr_flow = market_score(raw_flow).rename("KOSPI investor flow")
    matched = calibrate(flags, spy_flow, spy.index)
    rows, uncertain, regimes = [], [], []
    rng = np.random.default_rng(1612)
    for study, configuration in [("actual", ACTUAL), ("proxy", PROXY)]:
        markets = active_markets(configuration)
        quotes = read_prices(data, markets)
        start, end = PERIODS[study]["full"]
        kr_days = quotes["069500"].loc[start:end].index
        if not kr_days.equals(raw_flow.loc[start:end].index):
            raise ValueError("Korean price and flow dates differ")
        us_days = quotes["GOOGL"].loc[start:end].index
        for market, group in markets.items():
            for symbol in group:
                if not quotes[symbol].loc[start:end].index.equals(kr_days if market == "KR" else us_days):
                    raise ValueError(f"Trading calendar differs for {symbol}")
        days = kr_days.union(us_days)
        rates = rates_at_open(fx, days, 2)
        weights = {mode: make_policy(quotes, markets, flags, kr_flow, spy_flow, mode, start, matched)
                   for mode in MODES}
        sample = kr_days
        observed = pd.concat([available(flags[c], sample, 2) for c in flags], axis=1)
        observed["risk_points"] = observed.sum(axis=1)
        observed["macro_weekly"] = weekly(observed.risk_points)
        observed["kr_flow_weekly"] = weekly(available(kr_flow, sample, 1, max_gap=14))
        observed["us_flow_weekly"] = weekly(available(spy_flow, sample, 2))
        observed.insert(0, "study", study)
        regimes.append(observed)
        for bps in (10, 20, 30):
            runs = {}
            for name, weight in weights.items():
                values = simulate(quotes, weight, rates, bps, bps, markets=markets, cash_reserve=0.15)
                if not values.cash_weight.add(values.kr_weight).add(values.us_weight).sub(1).abs().lt(1e-9).all():
                    raise AssertionError("Positions do not reconcile")
                runs[name] = values
                for label, (a, b) in PERIODS[study].items():
                    met = performance(values.loc[a:b])
                    rows.append({"study": study, "model": name, "period": label, "cost_bps": bps,
                                 **met, "calmar": met["cagr"]/-met["mdd"]})
            if bps == 20:
                keys = ["full"] if study == "actual" else ["2020_2026"]
                for key in keys:
                    a, b = PERIODS[study][key]
                    first = runs["v2"].loc[a:b]
                    years = ((first.index[-1] - first.index[0]).days + 1) / 365.2425
                    for name in ("macro", "flow", "joint", "joint_tactical", "matched_cash"):
                        low, high = compare_bootstrap(first, runs[name].loc[a:b], years, rng)
                        uncertain.append({"study": study, "period": key, "model": name,
                                          "annual_log_diff_low": low, "annual_log_diff_high": high})
    pd.DataFrame(rows).round(8).to_csv(out / "macro_summary.csv", index=False)
    pd.DataFrame(uncertain).round(8).to_csv(out / "macro_bootstrap.csv", index=False)
    pd.concat(regimes).to_csv(out / "macro_signals.csv", index_label="date")
    print(f"Portfolio comparisons: {len(rows)}; training core multiplier: {matched:.6f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.download:
        download(args.data)
        download_extra(args.data)
    run(args.data, args.out)
