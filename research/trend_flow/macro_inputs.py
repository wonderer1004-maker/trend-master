"""Download market macro observations and KOSPI investor-market aggregates."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

import pandas as pd

import fetch_data
from fetch_data import END, INSTITUTIONS, flow_page, prices

INDICATORS = ("^TNX", "^VIX", "HYG", "SHY")
FLOW_START = "20151001"


def download_extra(root):
    root.mkdir(parents=True, exist_ok=True)
    fetch_data.START = "2015-01-01"
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = {symbol: pool.submit(prices, symbol) for symbol in INDICATORS}
        pages = list(pool.map(lambda i: flow_page("KOSPI", i), range(29)))
        for symbol, job in jobs.items():
            data = job.result()
            data.to_csv(root / f"{symbol}.csv", index_label="date")
            print(symbol, len(data), data.index[0].date(), data.index[-1].date(), flush=True)
    flow = []
    seen = set()
    for page in pages:
        for row in page:
            day = row["bizdate"]
            if day in seen:
                raise ValueError(f"Overlapping flow pages: {day}")
            seen.add(day)
            if FLOW_START <= day <= END.replace("-", ""):
                amounts = {x["investorGubun"]: int(x["diffValue"]) for x in row["netAmounts"]}
                if abs(sum(amounts.values())) >= 10_000_000:
                    raise ValueError(f"Unbalanced investor flows {day}")
                flow.append([pd.Timestamp(day), amounts["9000"] + amounts.get("9001", 0),
                             sum(amounts.get(code, 0) for code in INSTITUTIONS)])
    if not seen or min(seen) > FLOW_START:
        raise ValueError("Incomplete KOSPI investor flow history")
    table = pd.DataFrame(flow, columns=["date", "foreign", "institution"])
    table.set_index("date", verify_integrity=True).sort_index().to_csv(root / "flow_long.csv")
    print("KOSPI", len(flow), min(seen), max(seen), flush=True)


if __name__ == "__main__":
    download_extra(Path(sys.argv[1]))
