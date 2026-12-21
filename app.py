"""Live BI2X/BI2XUSD data feed API (Render-ready).

Two interfaces, one deterministic generator:

1. Plain feed (JSON or CSV):
     GET /              -> current tick (JSON default, ?format=csv / Accept: text/csv)
     GET /tick?ts=<ms>  -> tick for a specific millisecond timestamp
     GET /health        -> liveness check

2. TradingView UDF datafeed (for the charting library):
     GET /api/datafeed/config
     GET /api/datafeed/time
    GET /api/datafeed/symbols?symbol=BI2X/BI2XUSD
     GET /api/datafeed/search?query=...&limit=...
     GET /api/datafeed/history?symbol=...&from=<unix s>&to=<unix s>&resolution=1S|5S|...|1D

The first 7 days (604,800 ticks) are replayed at startup from the exact same
seeded global RNG stream that generate_seconds_prices.py uses, so every price
served in that window is byte-identical to next_7_days_seconds.csv / .json.
Past the 7-day window the feed continues deterministically (same daily-target
swings, bridged random walks) so it never stops and never loops. No state, no
database; identical requests get identical answers.
"""

import math
import os
import random
import threading
import time
from array import array

from flask import Flask, Response, jsonify, request

app = Flask(__name__)
# Keep JSON keys in the order we build them (symbol first, timestamp last)
# instead of Flask's alphabetical sorting.
app.json.sort_keys = False

SYMBOL = "BI2X/BI2XUSD"
# Milliseconds of tick index 0 (matches the generated 7-day dataset).
BASE_TS = 1788998400000  # 2026-09-10 00:00:00 UTC
BASE_SEC = BASE_TS // 1000
SECOND_MS = 1000
DAY_SECONDS = 86400
DAYS = 7
N_TICKS = DAYS * DAY_SECONDS  # 604,800 ticks in the static dataset window

# Chained daily targets for the first 7 days: day 0: 1 -> 5, ..., day 6: 8 -> 5.
DAY_POINTS = [1.0, 5.0, 3.0, 5.0, 9.0, 2.0, 8.0, 5.0]

# ~8% daily volatility expressed as per-second noise for the intraday walk.
SIGMA = 0.08 / math.sqrt(DAY_SECONDS)

# Palette of percentage swings used to extend the chart past day 7.
UP_MOVES = [0.6, 0.9, 1.3, 2.0, 3.0]
DOWN_MOVES = [-0.4, -0.55, -0.7, -0.8]

# Output caps for history requests (keeps each request fast).
MAX_SCAN_SECONDS = 150_000   # most recent seconds scanned per history request
MAX_BARS = 5_000             # bars returned per history request

# TradingView UDF resolution -> length in seconds.
RES_SECONDS = {
    "1S": 1,
    "5S": 5,
    "15S": 15,
    "30S": 30,
    "1": 60,
    "5": 300,
    "15": 900,
    "30": 1800,
    "60": 3600,
    "240": 14400,
    "1D": 86400,
}


# ------------------------------------------------------- dataset replay (7 days)

def _build_dataset():
    """Replay generate_seconds_prices.py's exact RNG stream and store it.

    The generator seeds one global random.Random(BASE_TS) and, per day, first
    draws one gauss per second for the Brownian bridge, then three uniforms
    per tick (high, low, volume). Replicating that draw order makes every
    stored value identical to the CSV/JSON export. Values are stored as raw
    doubles; formatting to 5/2 decimals later yields byte-equal strings.
    """
    rng = random.Random(BASE_TS)
    closes = array("d")
    highs = array("d")
    lows = array("d")
    vols = array("d")
    prev_close = DAY_POINTS[0]
    n = DAY_SECONDS

    for d in range(DAYS):
        start, end = DAY_POINTS[d], DAY_POINTS[d + 1]
        # Brownian bridge, same gauss order as the generator.
        w = [0.0]
        for _ in range(n):
            w.append(w[-1] + SIGMA * rng.gauss(0, 1))
        w_n = w[n]
        l0, l1 = math.log(start), math.log(end)
        for i in range(1, n + 1):
            frac = i / n
            logp = l0 + (l1 - l0) * frac + w[i] - frac * w_n
            open_ = prev_close
            close = math.exp(logp)
            high = max(open_, close) * (1 + rng.uniform(0.0002, 0.002))
            low = min(open_, close) * (1 - rng.uniform(0.0002, 0.002))
            volume = round(rng.uniform(0.05, 0.35), 2)
            closes.append(close)
            highs.append(high)
            lows.append(low)
            vols.append(volume)
            prev_close = close

    return closes, highs, lows, vols


DS_CLOSES, DS_HIGHS, DS_LOWS, DS_VOLS = _build_dataset()


# ------------------------------------------- deterministic continuation (> 7 days)

# _ext_targets[k] == price at the end of day k; starts from DAY_POINTS and
# grows lazily as wall-clock time moves past the initial 7 days.
_ext_targets = list(DAY_POINTS)

# day index -> array of 86401 log-prices (per second boundary), cached. Stored
# as a compact array('d') (~0.7 MB/day) so a couple of weeks stay cheap, and
# guarded by a lock because the warm-up thread and request threads both build
# days (an unlocked double-append to _ext_targets would corrupt the series).
_bridge_cache = {}
_ext_lock = threading.RLock()
MAX_CACHED_DAYS = 16


def end_of_day(day):
    """Price at the end of `day` (== start of day+1), deterministic forever."""
    with _ext_lock:
        while len(_ext_targets) - 1 <= day:
            k = len(_ext_targets) - 1  # next day to define
            rng = random.Random(424_242 + k)
            moves = UP_MOVES if rng.random() < 0.5 else DOWN_MOVES
            _ext_targets.append(_ext_targets[-1] * (1.0 + moves[rng.randrange(len(moves))]))
        return _ext_targets[day + 1]


def day_start(day):
    return DAY_POINTS[0] if day == 0 else end_of_day(day - 1)


def day_offsets(day):
    """Brownian-bridge log-price offsets for one day, start..end, reproducible."""
    cached = _bridge_cache.get(day)
    if cached is not None:
        return cached
    with _ext_lock:
        cached = _bridge_cache.get(day)
        if cached is None:
            cached = _build_day_offsets(day)
            _bridge_cache[day] = cached
            while len(_bridge_cache) > MAX_CACHED_DAYS:
                del _bridge_cache[min(_bridge_cache)]
        return cached


def _build_day_offsets(day):
    l0, l1 = math.log(day_start(day)), math.log(end_of_day(day))
    rng = random.Random(777 + day)
    n = DAY_SECONDS
    w = [0.0]
    for _ in range(n):
        w.append(w[-1] + SIGMA * rng.gauss(0, 1))
    w_n = w[n]

    offsets = array("d")
    for k in range(n + 1):
        frac = k / n
        offsets.append(l0 + (l1 - l0) * frac + w[k] - frac * w_n)
    return offsets


def rnd01(j, salt):
    """Cheap deterministic pseudo-random in [0, 1) for a tick index `j`."""
    x = math.sin(j * 12.9898 + salt * 78.233) * 43758.5453
    return x - math.floor(x)


def _extended_ohlc(j):
    """OHLCV for ticks past the 7-day window (day index >= DAYS)."""
    day, pos = divmod(j, DAY_SECONDS)
    pos += 1  # 1..86400 boundary index inside the day
    offsets = day_offsets(day)
    open_ = math.exp(offsets[pos - 1])
    close = math.exp(offsets[pos])
    high = max(open_, close) * (1 + 0.0002 + 0.0018 * rnd01(j, 1))
    low = min(open_, close) * (1 - 0.0002 - 0.0018 * rnd01(j, 2))
    volume = 0.05 + 0.30 * rnd01(j, 3)
    return open_, high, low, close, volume


def second_ohlc(j):
    """OHLCV floats of the tick with 0-based index `j` (dataset-exact)."""
    if j < N_TICKS:
        open_ = DAY_POINTS[0] if j == 0 else DS_CLOSES[j - 1]
        return open_, DS_HIGHS[j], DS_LOWS[j], DS_CLOSES[j], DS_VOLS[j]
    return _extended_ohlc(j)


def tick_at(ts_ms):
    """Full tick dict for the second containing ts_ms (plain feed format)."""
    elapsed = max(1, (ts_ms - BASE_TS) // SECOND_MS)
    j = elapsed - 1
    open_, high, low, close, volume = second_ohlc(j)
    return {
        "symbol": SYMBOL,
        "rate": f"{close:.5f}",
        "high": f"{high:.5f}",
        "low": f"{low:.5f}",
        "open": f"{open_:.5f}",
        "close": f"{close:.5f}",
        "volume": f"{volume:.2f}",
        "timestamp": str(BASE_TS + elapsed * SECOND_MS),
    }


# ------------------------------------------------------------------ plain feed

CSV_FIELDS = ["symbol", "rate", "high", "low", "open", "close", "volume", "timestamp"]


def tick_to_csv(tick):
    return ",".join(CSV_FIELDS) + "\n" + ",".join(tick[f] for f in CSV_FIELDS) + "\n"


def wanted_format():
    fmt = request.args.get("format", "").lower()
    if fmt == "csv" or "text/csv" in request.headers.get("Accept", ""):
        return "csv"
    return "json"


def respond(tick):
    if wanted_format() == "csv":
        return Response(tick_to_csv(tick), mimetype="text/csv")
    return jsonify(tick)


@app.get("/")
def current_tick():
    return respond(tick_at(int(time.time() * 1000)))


@app.get("/tick")
def query_tick():
    ts = request.args.get("ts", type=int)
    if ts is None:
        ts = int(time.time() * 1000)
    return respond(tick_at(ts))


@app.get("/health")
def health():
    return jsonify({"status": "ok", "symbol": SYMBOL})


# ------------------------------------------- TradingView UDF datafeed endpoints

@app.get("/api/datafeed/config")
def datafeed_config():
    return jsonify(
        {
            "supports_search": True,
            "supports_group_request": False,
            "supports_marks": False,
            "supports_timescale_marks": False,
            "supports_time": True,
            "supports_time_scale": True,
            "supported_resolutions": list(RES_SECONDS.keys()),
        }
    )


@app.get("/api/datafeed/time")
def datafeed_time():
    return jsonify({"serverTime": int(time.time())})


@app.get("/api/datafeed/symbols")
def datafeed_symbols():
    symbol = request.args.get("symbol", SYMBOL)
    return jsonify(
        {
            "symbol": symbol,
            "ticker": symbol,
            "full_name": symbol,
            "description": f"{symbol} (live synthetic feed)",
            "exchange": "BITDX",
            "type": "crypto",
            "session": "24x7",
            "timezone": "UTC",
            "minmov": 1,
            "pricescale": 100000,
            "tick_size": 0.00001,
            "has_intraday": True,
            "has_seconds": True,
            "has_daily": True,
            "has_weekly_and_monthly": False,
            "supported_resolutions": list(RES_SECONDS.keys()),
            "volume_precision": 2,
            "data_status": "streaming",
        }
    )


@app.get("/api/datafeed/search")
def datafeed_search():
    q = (request.args.get("query") or request.args.get("q") or "").strip().lower()
    limit = request.args.get("limit", type=int) or 30
    matches = q in SYMBOL.lower() or q == ""
    return jsonify(
        [
            {
                "symbol": SYMBOL,
                "ticker": SYMBOL,
                "full_name": SYMBOL,
                "description": f"{SYMBOL} (live synthetic feed)",
                "exchange": "BITDX",
                "type": "crypto",
            }
        ][:limit]
        if matches
        else []
    )


# Every result here is a pure function of its inputs (same doc-comment
# guarantee the whole module makes: "identical requests get identical
# answers"), so caching is always safe — never stale, never wrong, just
# skips redoing the same per-second Python loop for a request the same
# range/resolution has already computed. Frequent in practice: TradingView's
# own chart re-requests the same visible range on resize/redraw, and this
# proxy's own callers (Dex-Backend, PropFirm Backend) already retry on
# failure with the same "to"/countback, which without this cache meant a
# retry paid the exact same slow scan that was already timing out.
#
# Bounded with a simple full-clear at capacity rather than real LRU
# eviction: at _HIST_CACHE_MAX entries covering the request patterns this
# feed actually sees (a handful of resolutions × a slowly-advancing "now"),
# a full clear costs at most one slow re-scan for whatever's in flight —
# far simpler than tracking access order for a gain that wouldn't be
# noticeable at this scale.
_HIST_CACHE_MAX = 500
_hist_cache = {}
_hist_cache_lock = threading.Lock()


def _cached_history(key, compute):
    with _hist_cache_lock:
        hit = _hist_cache.get(key)
    if hit is not None:
        return hit
    result = compute()
    with _hist_cache_lock:
        if len(_hist_cache) >= _HIST_CACHE_MAX:
            _hist_cache.clear()
        _hist_cache[key] = result
    return result


# ---- minute-bar store -------------------------------------------------------
#
# Every resolution of 1 minute or more is derived from cached 1-minute bars
# instead of walking raw seconds. A minute that is fully covered never changes
# (the feed is deterministic), so it is computed once and kept; a chart load
# then only aggregates a few thousand cached minutes instead of re-scanning
# up to 150,000 seconds. Only the still-forming minute is ever recomputed.
#
# Minute starting at unix second M covers ticks whose end second is in
# [M, M+59], i.e. j in [M-BASE_SEC-1, M-BASE_SEC+58] — the same alignment the
# per-second bucketing used, so bar boundaries are unchanged.
MINUTE = 60
_minute_bars = {}  # minute start (unix s) -> (open, high, low, close, volume)
MINUTE_CACHE_MAX = 60_000
_minute_lock = threading.Lock()
# Largest history window served for a minute-or-larger resolution, and the cap
# on never-seen minutes one request may compute (bounds cold-cache latency
# while the warm-up thread is still filling the store).
MAX_HISTORY_SECONDS = 14 * DAY_SECONDS
MAX_COLD_MINUTES = 3000


def _minute_range_j(m):
    """Inclusive tick-index range (clipped to >= 0) of the minute starting at m."""
    a = m - BASE_SEC - 1
    return max(a, 0), a + MINUTE - 1


def _aggregate_ticks(j_from, j_to):
    open_, high, low, close, volume = second_ohlc(j_from)
    for j in range(j_from + 1, j_to + 1):
        o, h, l, c, v = second_ohlc(j)
        if h > high:
            high = h
        if l < low:
            low = l
        close = c
        volume += v
    return (open_, high, low, close, volume)


def _is_cached_minute(m):  # cold-minute budgeting only
    return m in _minute_bars


def _get_minute(m, limit_j):
    """Minute bar for start m, using only ticks <= limit_j. Fully-covered
    minutes are cached; a partial (still forming) minute is not."""
    j_from, j_to = _minute_range_j(m)
    full = j_to <= limit_j
    # A cached bar is a *complete* minute: only reuse it when this request
    # reaches the end of that minute, otherwise a request ending mid-minute
    # (e.g. the live "now" poll) would see ticks from its own future.
    if full:
        bar = _minute_bars.get(m)
        if bar is not None:
            return bar
    bar = _aggregate_ticks(j_from, min(j_to, limit_j))
    if full:
        with _minute_lock:
            if len(_minute_bars) >= MINUTE_CACHE_MAX:
                keep = sorted(_minute_bars)[MINUTE_CACHE_MAX // 2:]
                for k in [k for k in _minute_bars if k < keep[0]]:
                    del _minute_bars[k]
            _minute_bars[m] = bar
    return bar


def _history_subday(from_j, to_j, bucket_sec):
    """OHLCV buckets for ticks j in [from_j, to_j]."""
    if bucket_sec < MINUTE:
        # Sub-minute resolutions aren't used by the trade UI; keep the plain
        # per-second scan (bounded by MAX_SCAN_SECONDS, cached by range).
        return _cached_history(
            ("subday", from_j, to_j, bucket_sec),
            lambda: _history_subday_uncached(from_j, to_j, bucket_sec),
        )
    return _history_from_minutes(from_j, to_j, bucket_sec)


def _history_from_minutes(from_j, to_j, bucket_sec):
    first_min = (BASE_SEC + from_j + 1) // MINUTE * MINUTE
    last_min = (BASE_SEC + to_j + 1) // MINUTE * MINUTE

    # Walk backwards from the newest minute so the freshest bars are always
    # present; stop once the window is full, MAX_BARS buckets are covered, or
    # too many never-computed minutes have been queued (cold-start bound).
    minutes = []
    cold = 0
    buckets_seen = set()
    m = last_min
    while m >= first_min:
        b = m // bucket_sec * bucket_sec
        if b not in buckets_seen:
            if len(buckets_seen) >= MAX_BARS:
                break
            buckets_seen.add(b)
        if not _is_cached_minute(m):
            cold += 1
            if cold > MAX_COLD_MINUTES:
                break
        minutes.append(m)
        m -= MINUTE
    minutes.reverse()

    buckets = {}
    for m in minutes:
        o, h, l, c, v = _get_minute(m, to_j)
        b = m // bucket_sec * bucket_sec
        agg = buckets.get(b)
        if agg is None:
            buckets[b] = [o, h, l, c, v]
        else:
            if h > agg[1]:
                agg[1] = h
            if l < agg[2]:
                agg[2] = l
            agg[3] = c
            agg[4] += v

    times = sorted(buckets)[-MAX_BARS:]
    if not times:
        return {"s": "no_data"}
    out = {"s": "ok", "t": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    for t in times:
        o, h, l, c, v = buckets[t]
        out["t"].append(t)
        out["o"].append(round(o, 5))
        out["h"].append(round(h, 5))
        out["l"].append(round(l, 5))
        out["c"].append(round(c, 5))
        out["v"].append(round(v, 2))
    return out


def _warm_minute_store():
    """Fill the minute store for the most recent days in the background, so
    the first chart load after a (re)start doesn't pay for cold minutes."""
    try:
        now_j = int(time.time()) - BASE_SEC - 1
        start = max(0, now_j - MAX_HISTORY_SECONDS)
        m = (BASE_SEC + start + 1) // MINUTE * MINUTE
        end = (BASE_SEC + now_j + 1) // MINUTE * MINUTE - MINUTE  # full minutes only
        while m <= end:
            _get_minute(m, now_j)
            m += MINUTE
    except Exception:  # never let warm-up take the worker down
        pass


if os.environ.get("FEED_WARMUP", "1") != "0":
    threading.Thread(target=_warm_minute_store, daemon=True).start()


def _history_subday_uncached(from_j, to_j, bucket_sec):
    buckets = {}  # bucket start (unix s) -> [open, high, low, close, volume]
    for j in range(from_j, to_j + 1):
        tick_end_sec = BASE_SEC + j + 1
        bucket = (tick_end_sec // bucket_sec) * bucket_sec
        open_, high, low, close, volume = second_ohlc(j)
        agg = buckets.get(bucket)
        if agg is None:
            buckets[bucket] = [open_, high, low, close, volume]
        else:
            if high > agg[1]:
                agg[1] = high
            if low < agg[2]:
                agg[2] = low
            agg[3] = close
            agg[4] += volume

    times = sorted(buckets)[-MAX_BARS:]
    if not times:
        return {"s": "no_data"}
    out = {"s": "ok", "t": [], "o": [], "h": [], "l": [], "c": [], "v": []}
    for t in times:
        o, h, l, c, v = buckets[t]
        out["t"].append(t)
        out["o"].append(round(o, 5))
        out["h"].append(round(h, 5))
        out["l"].append(round(l, 5))
        out["c"].append(round(c, 5))
        out["v"].append(round(v, 2))
    return out


def _history_daily(d0, d1):
    """One candle per generated day (aligned to the feed's day boundaries)."""
    times, os_, hs, ls, cs, vs = [], [], [], [], [], []
    for d in range(d0, d1 + 1):
        if len(times) >= MAX_BARS:
            break
        open_ = day_start(d)
        close = end_of_day(d)
        # small deterministic wick + volume around the day's open/close
        hi = max(open_, close) * (1 + 0.005 + 0.01 * rnd01(d + 10**6, 5))
        lo = min(open_, close) * (1 - 0.005 - 0.01 * rnd01(d + 10**6, 6))
        vol = 17280.0 * (0.90 + 0.20 * rnd01(d + 10**6, 7))
        times.append(BASE_SEC + d * DAY_SECONDS)
        os_.append(round(open_, 5))
        hs.append(round(hi, 5))
        ls.append(round(lo, 5))
        cs.append(round(close, 5))
        vs.append(round(vol, 2))
    if not times:
        return {"s": "no_data"}
    return {"s": "ok", "t": times, "o": os_, "h": hs, "l": ls, "c": cs, "v": vs}


@app.get("/api/datafeed/history")
def datafeed_history():
    res = request.args.get("resolution", "1")
    bucket_sec = RES_SECONDS.get(res)
    if bucket_sec is None:
        return jsonify({"s": "error", "errmsg": f"unsupported resolution: {res}"}), 400

    now = int(time.time())
    to = int(request.args.get("to", now))
    from_ = request.args.get("from")
    countback = request.args.get("countback", type=int)
    if from_ is None and countback:
        from_ = to - countback * bucket_sec
    if from_ is None:
        from_ = to - 1000 * bucket_sec
    from_ = max(int(from_), BASE_SEC)
    to = max(int(to), from_)

    if res == "1D":
        d0 = (from_ - BASE_SEC - 1) // DAY_SECONDS
        d1 = (to - BASE_SEC - 1) // DAY_SECONDS
        if d1 < d0:
            return jsonify({"s": "no_data", "nextTime": BASE_SEC})
        return jsonify(_history_daily(d0, d1))

    # tick j ends at unix second BASE_SEC + j + 1
    j_start = max(0, from_ - BASE_SEC - 1)
    j_end = to - BASE_SEC - 1
    if j_end < j_start:
        return jsonify({"s": "no_data", "nextTime": BASE_SEC + 1})
    max_span = MAX_HISTORY_SECONDS if bucket_sec >= MINUTE else MAX_SCAN_SECONDS
    if j_end - j_start + 1 > max_span:
        j_start = j_end - max_span + 1
    return jsonify(_history_subday(j_start, j_end, bucket_sec))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
