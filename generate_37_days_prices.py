"""Generate next_37_days_seconds.csv from the hourly anchors in Hourly price.xlsx.

Every hourly price in the Excel sheet becomes an anchor; each one-hour gap is
filled with 3,600 one-second ticks using a Brownian bridge in log space (same
technique as generate_seconds_prices.py), so between two hourly anchors the
price wanders up and down realistically yet always closes exactly on the next
hourly price. Segments that touch a zero price use a plain linear ramp instead
(before the LAUNCH_PRICE flooring is applied, none remain).

Per-tick volume is drawn uniformly between 0.5M and 3M.

Output columns match next_7_days_seconds.csv exactly:
    symbol,rate,high,low,open,close,timestamp,volume
"""

import datetime as dt
import math
import random

import openpyxl

XLSX_PATH = "Hourly price.xlsx"
OUT_CSV = "next_37_days_seconds.csv"
SYMBOL = "BI2X/BI2XUSD"
DAY_SECONDS = 86400
HOUR_SECONDS = 3600
N_DAYS = 37
N_HOURS = N_DAYS * 24  # 888 hourly anchors

# Pre-launch hours in the sheet are exactly 0; floor them at this price.
LAUNCH_PRICE = 0.10

# Per-second volume range (realistic trading volume scale).
VOLUME_MIN = 500_000
VOLUME_MAX = 3_000_000

# Same per-second volatility as the 7-day dataset (~8% daily vol).
SIGMA = 0.08 / math.sqrt(DAY_SECONDS)

BASE_TS = int(
    dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc).timestamp() * 1000
)  # 2026-10-01 00:00:00 UTC — the DATE column of the Excel's first block
assert BASE_TS == 1790812800000


def load_anchors():
    """Return the 888 hourly prices (one per hour of the 37 days)."""
    wb = openpyxl.load_workbook(XLSX_PATH, data_only=True)
    ws = wb["Sheet 1"]
    points = []
    for _date, time_, price in ws.iter_rows(min_row=3, values_only=True):
        if price is None:
            continue
        points.append((time_.hour, float(price)))

    # The sheet has one extra stub row (day 38, 00:00 -> 50) with no following
    # data; drop it.
    assert points[-1] == (0, 50.0), f"unexpected trailing point: {points[-1]}"
    points = points[:-1]
    assert len(points) == N_HOURS - 1, (
        f"expected {N_HOURS - 1} hourly points, got {len(points)}"
    )  # day 37 has no 23:00 value in the sheet
    assert all(h == i % 24 for i, (h, _p) in enumerate(points)), (
        "hour column is not a clean 0..23 sequence"
    )

    prices = [p for _h, p in points]
    # Day 37 is missing its 22:00->23:00 and 23:00->24:00 anchors; stay flat
    # at the last price so the file covers exactly 37 x 86,400 seconds.
    prices.extend([prices[-1], prices[-1]])

    # The sheet's first 10 anchors are exactly 0 (pre-launch hours). A price
    # feed showing 0.00000 is not realistic, so floor them at a small launch
    # price; hour 9 -> 10 then bridges 0.10 up to the sheet's first real
    # anchor of 1.0.
    prices = [p if p > 0 else LAUNCH_PRICE for p in prices]
    return prices


def generate():
    prices = load_anchors()
    rng = random.Random(BASE_TS)
    with open(OUT_CSV, "w") as f:
        write = f.write
        write("symbol,rate,high,low,open,close,timestamp,volume\n")

        tick = 0  # 0-based tick index; the tick ends at BASE_TS + (tick+1) s
        prev_close = prices[0]
        for seg in range(N_HOURS):
            p0, p1 = prices[seg], prices[seg + 1]
            use_log = p0 > 0 and p1 > 0
            if use_log:
                # Brownian bridge in log space: build the random walk for the
                # whole hour first, then pull it back to land exactly on p1.
                w = [0.0]
                for _ in range(HOUR_SECONDS):
                    w.append(w[-1] + SIGMA * rng.gauss(0, 1))
                l0, l1 = math.log(p0), math.log(p1)
                w_n = w[HOUR_SECONDS]

            for i in range(1, HOUR_SECONDS + 1):
                if use_log:
                    frac = i / HOUR_SECONDS
                    close = math.exp(l0 + (l1 - l0) * frac + w[i] - frac * w_n)
                else:
                    close = p0 + (p1 - p0) * i / HOUR_SECONDS
                open_ = prev_close
                hi, lo = (open_, close) if open_ >= close else (close, open_)
                if hi > 0:
                    high = hi * (1 + rng.uniform(0.0002, 0.002))
                    low = lo * (1 - rng.uniform(0.0002, 0.002))
                else:
                    high = low = 0.0
                volume = round(rng.uniform(VOLUME_MIN, VOLUME_MAX), 2)
                ts = BASE_TS + (tick + 1) * 1000
                write(
                    f"{SYMBOL},{close:.5f},{high:.5f},{low:.5f},"
                    f"{open_:.5f},{close:.5f},{ts},{volume:.2f}\n"
                )
                prev_close = close
                tick += 1
            if (seg + 1) % (5 * 24) == 0:
                print(f"  day {(seg + 1) // 24}/37 done (close {close:.5f})")

    assert tick == N_DAYS * DAY_SECONDS
    print(f"Wrote {tick} ticks to {OUT_CSV}")
    print(f"first tick ts: {BASE_TS + 1000}, last tick ts: {BASE_TS + tick * 1000}")
    print(f"last close: {prev_close:.5f}")


if __name__ == "__main__":
    generate()
