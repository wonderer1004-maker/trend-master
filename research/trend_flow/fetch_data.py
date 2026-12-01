"""Download daily price and investor flow snapshots for the research run."""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

START, END = "2019-01-01", "2026-11-30"
STUDY_START = "2022-04-01"
UNIVERSE = {
    "KR_stock": {"005930": "삼성전자", "000660": "SK하이닉스", "005380": "현대차",
                 "035420": "NAVER", "247540": "에코프로비엠", "086520": "에코프로"},
    "KR_etf": {"069500": "KODEX 200", "229200": "KODEX 코스닥150", "091160": "KODEX 반도체",
               "133690": "TIGER 미국나스닥100", "360750": "TIGER 미국S&P500",
               "379800": "KODEX 미국S&P500"},
    "US_stock": {s: s for s in ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA")},
    "US_etf": {s: s for s in ("SPY", "QQQ", "SCHD", "IWM", "SMH")},
    "leveraged": {"122630": "KODEX 레버리지", "233740": "KODEX 코스닥150레버리지",
                  "252670": "KODEX 200선물인버스2X", "TQQQ": "TQQQ"},
}
KOSPI = {"005930", "000660", "005380", "035420", "069500", "091160", "122630"}
KOSDAQ = {"247540", "086520", "229200", "233740"}
MARKET_FLOW = {**dict.fromkeys(KOSPI, "KOSPI"), **dict.fromkeys(KOSDAQ, "KOSDAQ")}
INSTITUTIONS = {"1000", "2000", "3000", "3100", "4000", "5000", "6000", "7000"}


def get(url, params):
    request = Request(url + "?" + urlencode(params), headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://stock.naver.com/market/stock/kr/trend/trader",
    })
    for attempt in range(3):
        try:
            with urlopen(request, timeout=25) as response:
                return response.read().decode()
        except OSError:
            if attempt == 2:
                raise
            time.sleep(1 + attempt)


def prices(symbol):
    if symbol.isdigit():
        data = ast.literal_eval(get("https://api.finance.naver.com/siseJson.naver", {
            "symbol": symbol, "requestType": 1, "startTime": START.replace("-", ""),
            "endTime": END.replace("-", ""), "timeframe": "day",
        }).strip())
        frame = pd.DataFrame(data[1:], columns=["date", "open", "high", "low", "close", "volume", "foreign_ownership"])
        frame["date"] = pd.to_datetime(frame.date, format="%Y%m%d")
    else:
        chart = json.loads(get(f"https://query2.finance.yahoo.com/v8/finance/chart/{symbol}", {
            "period1": int(pd.Timestamp(START, tz="UTC").timestamp()),
            "period2": int((pd.Timestamp(END, tz="UTC") + pd.Timedelta(days=1)).timestamp()),
            "interval": "1d", "events": "div,splits",
        }))["chart"]["result"][0]
        zone = chart["meta"]["exchangeTimezoneName"]
        date = pd.to_datetime(chart["timestamp"], unit="s", utc=True).tz_convert(zone)
        frame = pd.DataFrame(chart["indicators"]["quote"][0])
        frame["date"] = date.tz_localize(None).normalize()
        adjustment = pd.Series(chart["indicators"]["adjclose"][0]["adjclose"]) / frame.close
        for key in ["open", "high", "low", "close"]:
            frame[key] *= adjustment
    return frame.set_index("date", verify_integrity=True).sort_index().loc[START:END, ["open", "high", "low", "close", "volume"]]


def flow_page(market, page):
    data = json.loads(get("https://stock.naver.com/api/domestic/market/trend/daily", {
        "tradeType": "KRX", "marketType": market, "bizdate": END.replace("-", ""),
        "startIdx": page, "pageSize": 100,
    }))
    if int(data["number"]) != page:
        raise ValueError(f"Unexpected page for {market}: {page}")
    return data["content"]


def market_flow(market):
    rows = []
    # Sixty warm-up sessions suffice for the longest flow window used in the study.
    start = "20220101"
    for page in range(30):
        batch = flow_page(market, page)
        if not batch:
            raise ValueError(f"Insufficient {market} history")
        for row in batch:
            day = row["bizdate"]
            if day < start:
                return pd.DataFrame(rows, columns=["date", "foreign", "institution"]).set_index("date", verify_integrity=True).sort_index()
            date = pd.to_datetime(day, format="%Y%m%d")
            if date > pd.Timestamp(END):
                continue
            value = {x["investorGubun"]: int(x["diffValue"]) for x in row["netAmounts"]}
            if abs(sum(value.values())) >= 10_000_000:
                raise ValueError(f"{market}: investor categories fail to reconcile {day}")
            rows.append([date, value["9000"] + value.get("9001", 0),
                         sum(value.get(code, 0) for code in INSTITUTIONS)])
    raise ValueError(f"Insufficient {market} history")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, type=Path)
    args = parser.parse_args()
    args.data.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = {s: pool.submit(prices, s) for group in UNIVERSE.values() for s in group}
        jobs.update({m: pool.submit(market_flow, m) for m in ["KOSPI", "KOSDAQ"]})
        for name, job in jobs.items():
            data = job.result()
            data.to_csv(args.data / f"{name}.csv")
            print(name, len(data), data.index[0].date(), data.index[-1].date(), flush=True)


if __name__ == "__main__":
    main()
