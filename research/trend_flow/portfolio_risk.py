"""Compare portfolio risk rules on actual Korean ETFs and on longer proxies."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import numpy as np
import pandas as pd

import fetch_data
from fetch_data import END, get, prices
from portfolio import performance, rates_at_open, simulate
from validate import read

ACTUAL = {
    "KR": {"360750": .40, "133690": .15, "458730": .10, "214980": .10,
           "069500": .04, "005380": .03, "411060": 0},
    "US": {"GOOGL": .03, "VXUS": 0},
}
PROXY = {
    "KR": {"214980": .10, "069500": .04, "005380": .03},
    "US": {"SPY": .40, "QQQ": .15, "SCHD": .10, "GOOGL": .03, "GLD": 0, "VXUS": 0},
}
TACTICAL = {"069500", "005380", "GOOGL"}
PERIODS = {
    "actual": {"full": ("2024-01-02", END), "2024_2025": ("2024-01-02", "2025-12-31"),
               "2026_ytd": ("2026-01-01", END)},
    "proxy": {"full": ("2016-04-01", END), "2016_2019": ("2016-04-01", "2019-12-31"),
              "2020_2023": ("2020-01-01", "2023-12-31"), "2020_2026": ("2020-01-01", END),
              "2024_2026": ("2024-01-01", END), "2018_q4": ("2018-10-01", "2018-12-31"),
              "2020_q1": ("2020-01-01", "2020-03-31"), "2022_h1": ("2022-01-01", "2022-06-30")},
}
PRIMARY = ("v2", "cash10", "trend200", "vol16", "gold5", "global10", "trend_gold")
SENSITIVITY = ("trend150", "trend250", "vol14", "vol18")


def get_fx():
    a = int(pd.Timestamp("2015-01-01", tz="UTC").timestamp())
    b = int((pd.Timestamp(END, tz="UTC") + pd.Timedelta(days=1)).timestamp())
    chart = json.loads(get("https://query2.finance.yahoo.com/v8/finance/chart/USDKRW=X", {
        "period1": a, "period2": b, "interval": "1d",
    }))["chart"]["result"][0]
    clock = pd.to_datetime(chart["timestamp"], unit="s", utc=True)
    dates = clock.tz_convert(chart["meta"]["exchangeTimezoneName"]).tz_localize(None).normalize()
    fx = pd.Series(chart["indicators"]["quote"][0]["close"], index=dates, name="close").dropna()
    return fx[~fx.index.duplicated(keep="last")].sort_index()


def download(root):
    root.mkdir(parents=True, exist_ok=True)
    fetch_data.START = "2015-01-01"
    symbols = {s for market in (ACTUAL, PROXY) for weights in market.values() for s in weights}
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = {s: pool.submit(prices, s) for s in sorted(symbols)}
        jobs["fx"] = pool.submit(get_fx)
        for name, job in jobs.items():
            frame = job.result()
            if frame.empty:
                raise ValueError(f"No data: {name}")
            frame.to_csv(root / f"{name}.csv", index_label="date")
            print(name, len(frame), str(frame.index[0].date()), str(frame.index[-1].date()), flush=True)


def monthly_scale(day_index, scale):
    months = day_index.to_period("M")
    first = np.r_[True, months[1:] != months[:-1]]
    scaled = scale.reindex(day_index, method="ffill")
    return scaled.where(first).ffill()


def read_prices(root, markets):
    quotes = {symbol: read(root / f"{symbol}.csv") for group in markets.values() for symbol in group}
    for name, table in quotes.items():
        if table.empty or table.isna().any().any() or (table[["open", "close"]] <= 0).any().any():
            raise ValueError(f"Missing or invalid prices: {name}")
        if table.close.pct_change().abs().gt(0.55).any():
            raise ValueError(f"Extreme price change: {name}")
    return quotes


def policy(quotes, markets, mode, start, fx):
    is_proxy = markets is PROXY
    core = ("SPY", "QQQ", "SCHD") if is_proxy else ("360750", "133690", "458730")
    gold = "GLD" if is_proxy else "411060"
    base = {s: w for market in markets.values() for s, w in market.items()}
    scale = pd.Series(1.0, index=quotes[core[0]].index)
    close = quotes[core[0]].close
    if is_proxy:
        close = close * rates_at_open(fx, close.loc["2015-02-01":].index, 2)
        close = close.dropna()

    if mode.startswith("trend"):
        length = 200 if mode == "trend_gold" else int(mode[5:])
        if close.loc[:start].iloc[:-1].size < length:
            raise ValueError("Insufficient trend warm-up")
        ratio = close / close.rolling(length).mean()
        # Hysteresis to avoid switching on minor movements around the average.
        state = pd.Series(np.nan, index=ratio.index)
        state.loc[ratio < 0.99] = 0.70
        state.loc[ratio > 1.01] = 1.0
        scale = state.ffill().fillna(1.0).shift(1)
    elif mode.startswith("vol"):
        volatility = close.pct_change().rolling(40).std() * np.sqrt(252)
        scale = ((int(mode[3:]) / 100) / volatility).clip(0.65, 1.0).shift(1)
    elif mode == "cash10":
        scale *= 55 / 65

    if mode in {"gold5", "trend_gold"}:
        base[core[0]] -= 0.05
        base[gold] = 0.05
    if mode == "global10":
        base[core[0]] -= 0.05
        base[core[1]] -= 0.05
        base["VXUS"] = 0.10

    out = {}
    for symbol, bars in quotes.items():
        close_price = bars.close
        dates = bars.loc[start:END].index
        if symbol in core:
            if dates[0] < scale.dropna().index[0]:
                raise ValueError(f"Insufficient risk filter warm-up {symbol}")
            w = base[symbol] * monthly_scale(dates, scale)
        elif symbol in TACTICAL:
            long = close_price.rolling(200).mean()
            recent = close_price.rolling(60).mean()
            w = base[symbol] * 0.75 * ((close_price > long) & (recent > long)).shift(1, fill_value=False)
        else:
            w = pd.Series(base[symbol], index=dates)
        out[symbol] = w.loc[dates]
        if out[symbol].isna().any():
            raise ValueError(f"Missing weights: {symbol}")
    return out


def compare_bootstrap(base, candidate, years, rng, block=20):
    a, b = base["return"].to_numpy(), candidate["return"].to_numpy()
    count = len(a)
    n_blocks = int(np.ceil(count / block))
    sample = rng.integers(0, count - block + 1, size=(2000, n_blocks))
    indices = (sample[:, :, None] + np.arange(block)).reshape(len(sample), -1)[:, :count]
    log_diff = (np.log1p(b[indices]) - np.log1p(a[indices])).sum(axis=1) / years
    lo, hi = np.quantile(log_diff, [.025, .975])
    return lo, hi


def run(data, out):
    out.mkdir(parents=True, exist_ok=True)
    fx = read(data / "fx.csv").close
    rows, boot = [], []
    rng = np.random.default_rng(2603)
    for study, markets in (("actual", ACTUAL), ("proxy", PROXY)):
        quotes = read_prices(data, markets)
        start, end = PERIODS[study]["full"]
        days = quotes["069500"].index.union(quotes["GOOGL"].index)
        days = days[(days >= start) & (days <= end)]
        for market, symbols in markets.items():
            reference = quotes["069500" if market == "KR" else "GOOGL"].loc[start:end].index
            for symbol in symbols:
                if not quotes[symbol].loc[start:end].index.equals(reference):
                    raise ValueError(f"Market calendar differs for {symbol}")
        rates = rates_at_open(fx, days, 2)
        weights = {m: policy(quotes, markets, m, start, fx) for m in PRIMARY + SENSITIVITY}
        for bps in (10, 20, 30):
            sequences = {}
            for name, target in weights.items():
                values = simulate(quotes, target, rates, bps, bps, markets=markets, cash_reserve=.15)
                if not values.cash_weight.add(values.kr_weight).add(values.us_weight).sub(1).abs().lt(1e-9).all():
                    raise AssertionError("Positions do not reconcile")
                sequences[name] = values
                for period, (first, last) in PERIODS[study].items():
                    segment = values.loc[first:last]
                    m = performance(segment)
                    rows.append({"study": study, "model": name, "period": period, "cost_bps": bps,
                                 **m, "calmar": m["cagr"] / -m["mdd"],
                                 "worst_month": (segment["return"].add(1).resample("ME").prod()-1).min()})
            if bps == 20:
                for name in PRIMARY[1:]:
                    years = ((rates.index[-1] - rates.index[0]).days + 1) / 365.2425
                    lo, hi = compare_bootstrap(sequences["v2"], sequences[name], years, rng)
                    boot.append({"study": study, "model": name, "annual_log_diff_low": lo,
                                 "annual_log_diff_high": hi})
    pd.DataFrame(rows).round(8).to_csv(out / "risk_summary.csv", index=False)
    pd.DataFrame(boot).round(8).to_csv(out / "risk_bootstrap.csv", index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    if args.download:
        download(args.data)
    run(args.data, args.out)
