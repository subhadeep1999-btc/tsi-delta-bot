"""
tsi_strat.py - SYSTEM 3: your TradingView "TSI Strategy - EMA Trend Filter" (BTCUSD, Delta India).

Rules (same as the Pine file, candle by candle):
  - TSI(long, short) with a signal EMA. Crossover = BUY, crossunder = SELL, taken at the candle close.
  - EMA 1 only LABELS the trade: close >= EMA = UPTREND, below = DOWNTREND. It never blocks a trade, except the two counter-trend
    cases (Buy in DOWNTREND, Sell in UPTREND), which can be switched off and have their own stop loss and target.
  - Stop loss: previous candle / previous 2 candles / points. Target: points or Risk:Reward / none.
  - Hold: the opposite crossover is ignored while a trade is open (or it reverses the trade when hold is off).
  - FLIP (counter-trend trades): if the stop loss is hit, an opposite trade opens at the stop price, with the MAIN stop loss and target.
  - RE-ENTRY (reverse): after a stop loss, one trade in the opposite direction at the candle close, with its own stop loss and target.
  - RE-ENTRY (same direction), normal trades only: after a stop loss a stop order waits at the ORIGINAL entry price; if price comes back
    the same trade is taken again (same stop and target). A new crossover cancels it.
  - A candle is tested the way TradingView tests it: open -> high -> low -> close when the high is nearer to the open than the low,
    otherwise open -> low -> high -> close. If stop and target are both inside one candle, the one met first wins.

MODES
  paper (default): nothing is sent to Delta. Everything is computed on the candles, exactly like the TradingView strategy tester.
  real: type  real  then  confirm. The same strategy, but with real orders on Delta: market entry right after the signal candle closes (the open of the
        next candle), exchange stop loss and exchange target. The FLIP is a stop-and-reverse order at the stop price. The same-direction
        re-entry is a stop order at the old entry price. The new stop loss / target of a flip or re-entry trade are placed at the next check
        (the cron job runs every minute). Type  paper  to go back.
SKIPPED TRADES (real mode): when a real trade cannot be opened (signal older than 10 minutes, order rejected, no balance ...) it is not forgotten.
  It becomes a GHOST trade: followed in the background with its planned entry, stop loss and target (no late entry). While it lives no new
  signal is taken. When the price touches its stop loss (checked every minute with 1-minute candles) the flip / re-entry you set is done for real,
  at once for the flip (only if the price is still near, settings 47-48), at the candle close for the re-entries. When it ends at the target, or
  nothing follows, the cycle is complete and new signals are taken again. Ghost trades are never counted in the totals.
  stop = no new trades. An open trade keeps its stop loss and target. exit = close it now.

Settings are typed in Telegram as  number value  (see help). Called by systems.py once per run. State: tsi_strat_state.json.
"""
import os
import re
import io
import csv
import json
import math
import time

import requests

import hilega_bot as H
import tsi_bot as T

STATE_FILE = T.env("TS_STATE_FILE", "tsi_strat_state.json")
TRADE_LOG = T.env("TS_TRADE_LOG", "tsi_strat_trades.csv")
WAIT_MAX_SEC = T.env("TS_WAIT_MAX_SEC", 100)
TOUCH_PAPER = True        # paper mode: stop loss / target / flip / re-entries happen at the TOUCH (1-minute candles + live price), like the exchange does in real mode       # a run that starts at most this long before a candle close waits for it
PROBE_MAX_SEC = 90                                  # after the close, how long it keeps asking Delta for the finished candle
MAX_ENTRY_AGE = 600                                 # a REAL entry is never opened when the signal is older than this (seconds)
CATCH_UP_MAX = 6                                    # most candles handled in one run
CHART_CANDLES = 90
LOT = 0.001
LINE = H.LINE
B15 = 900
CONFIRM_SEC = 600

SOURCES = ("close", "open", "high", "low", "hl2", "hlc3", "ohlc4")

# ============================ the settings (number = what you type) ============================
SLM = {"candle": ["candle", "candles", "candlebased", "c", "1", "previouscandle"], "points": ["points", "point", "pts", "p", "2"]}
CND = {1: ["1", "one", "previouscandle", "prev", "prevcandle"], 2: ["2", "two", "previous2candles", "prev2"]}
LATE = {"near": ["near", "close", "n", "1", "nearprice"], "any": ["any", "anyway", "always", "a", "2", "market"]}
TPM = {"points": ["points", "point", "pts", "p", "1"], "rr": ["rr", "riskreward", "r", "2"]}
SRC = {s: [s, str(i + 1)] for i, s in enumerate(SOURCES)}


def block(pre, start, name, sl_mode, tp_pts_default=200.0):
    """The same seven stop loss / target settings, used for the main trade, the reverse re-entry and both counter-trend trades."""
    k = (lambda s: pre + s)
    return [
        (start + 0, k("sl_mode"), "Stop Loss Type", "choice", sl_mode, SLM),
        (start + 1, k("candle"), "Candle Based SL (1 or 2 candles)", "choice", 1, CND),
        (start + 2, k("sl_pts"), "SL Points", "float", 100.0, 0.01),
        (start + 3, k("use_tp"), "Enable Target", "bool", True, None),
        (start + 4, k("tp_mode"), "Target Type", "choice", "points", TPM),
        (start + 5, k("tp_pts"), "Target Points", "float", tp_pts_default, 0.01),
        (start + 6, k("rr"), "Risk:Reward Ratio", "float", 2.0, 0.1),
    ]


GROUPS = [
    ("TSI", [
        (1, "tsi_long", "TSI Long Length", "int", 25, 1),
        (2, "tsi_short", "TSI Short Length", "int", 13, 1),
        (3, "tsi_sig", "TSI Signal Length", "int", 13, 1),
        (4, "source", "Source", "choice", "close", SRC),
        (5, "tf", "Candle size in minutes (15 30 45 60 120 240)", "tf", 60, None),
    ]),
    ("EMA Trend Filter", [
        (6, "ema1", "EMA 1 Length (decides trend)", "int", 140, 1),
        (7, "ema2", "EMA 2 Length (0 = off, chart only)", "int", 0, 0),
    ]),
    ("Stop Loss", block("", 8, "Stop Loss", "candle")[:3]),
    ("Target", block("", 8, "Target", "candle")[3:]),
    ("Trade Management", [
        (15, "hold", "Ignore opposite crossover while in a trade", "bool", True, None),
    ]),
    ("Re-Entry (reverse trade after Stop Loss)", [(16, "re_on", "Enable", "bool", False, None)] +
     [(n + 9, k, l, t, d, x) for (n, k, l, t, d, x) in block("re_", 8, "", "points")]),
    ("Buy in DOWNTREND (counter-trend)", [(24, "bd_allow", "Allow this trade", "bool", True, None)] +
     [(n + 17, k, l, t, d, x) for (n, k, l, t, d, x) in block("bd_", 8, "", "candle")]),
    ("Sell in UPTREND (counter-trend)", [(32, "su_allow", "Allow this trade", "bool", True, None)] +
     [(n + 25, k, l, t, d, x) for (n, k, l, t, d, x) in block("su_", 8, "", "candle")]),
    ("Flip (opposite trade at the SL price, counter-trend only)", [
        (40, "flip_bd", "Buy in DOWNTREND hits SL -> SELL at SL price", "bool", False, None),
        (41, "flip_su", "Sell in UPTREND hits SL -> BUY at SL price", "bool", False, None),
    ]),
    ("Re-Entry (same direction at the original entry price)", [
        (42, "re_buy_up", "Buy in UPTREND", "bool", False, None),
        (43, "re_sell_dn", "Sell in DOWNTREND", "bool", False, None),
    ]),
    ("Money (budget is margin; size = budget x leverage)", [
        (44, "budget", "Budget $", "float", 10.0, 0.01),
        (45, "lev", "Leverage", "float", 25.0, 1.0),
        (46, "fee", "Fee % per side (paper)", "float", 0.05, 0.0),
    ]),
    ("Skipped trades (a skipped trade is followed in the background; its flip / re-entry is then done for real)", [
        (47, "late_mode", "Late flip / re-entry rule (near = only if the price is still near, any = always)", "choice", "near", LATE),
        (48, "late_pct", "'Near' = within this % of the stop loss distance of that trade", "float", 20.0, 0.0),
    ]),
]
# the block() offsets: main stop loss/target = 8..14, reverse = 17..23 (16 = enable), buy-downtrend = 25..31, sell-uptrend = 33..39
REG = {}
for _g, _rows in GROUPS:
    for _r in _rows:
        REG[_r[0]] = _r
DEFAULTS = {r[1]: r[4] for r in REG.values()}
DEFAULTS["running"] = False
BYKEY = {r[1]: r for r in REG.values()}


def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def parse_value(row, text):
    """-> (value, None) or (None, error)."""
    num, key, label, kind, default, extra = row
    t = (text or "").strip()
    if not t:
        return None, "%d needs a value (%s). Example: %d %s" % (num, label, num, show_val(default))
    if kind == "bool":
        n = norm(t)
        if n in ("on", "yes", "true", "1", "enable", "y"):
            return True, None
        if n in ("off", "no", "false", "0", "disable", "n"):
            return False, None
        return None, "%d is on / off (%s)" % (num, label)
    if kind == "choice":
        n = norm(t)
        for canon, aliases in extra.items():
            if n in [norm(a) for a in aliases] or n == norm(canon):
                return canon, None
        return None, "%d (%s) can be: %s" % (num, label, " / ".join(str(c) for c in extra))
    if kind == "tf":
        v = tf_of(norm(t))
        if v is None:
            return None, "%d (candle size) must be a multiple of 15 minutes, up to 1440. Example: %d 60 or %d 1h" % (num, num, num)
        return v, None
    try:
        v = float(t.replace(",", "").lstrip("$").rstrip("x%"))
    except ValueError:
        return None, "%d needs a number (%s). Example: %d %s" % (num, label, num, show_val(default))
    if not math.isfinite(v):
        return None, "%d needs a normal number" % num
    if kind == "int":
        if v != int(v):
            return None, "%d needs a whole number (%s)" % (num, label)
        v = int(v)
    if extra is not None and v < extra:
        return None, "%d (%s) must be at least %g" % (num, label, extra)
    if key == "lev" and v > 200:
        return None, "leverage can be 1 to 200"
    return v, None


def tf_of(n):
    m = re.fullmatch(r"(\d+)(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?", n)
    if not m:
        return None
    v = int(m.group(1))
    if m.group(2) and m.group(2).startswith("h"):
        v *= 60
    return v if 15 <= v <= 1440 and v % 15 == 0 else None


def show_val(v):
    if isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, float):
        return "%g" % v
    return str(v)


def tf_word(tf):
    return "%dh" % (tf // 60) if tf % 60 == 0 else "%dm" % tf


# ============================ state ============================
def fresh_totals():
    return {"closed": 0, "wins": 0, "pts": 0.0, "usd": 0.0}


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    cfg = st.setdefault("cfg", {})
    for k, v in DEFAULTS.items():
        cfg.setdefault(k, v)
    st.setdefault("mode", "paper")
    st.setdefault("real_ask", 0)
    st.setdefault("last_end", None)
    st.setdefault("pos", None)
    st.setdefault("pend", None)
    st.setdefault("cur", {"entry": None, "sl": None, "tp": None, "long": True, "is_re": False, "same_on": False, "is_same": False})
    st.setdefault("ext_exit", None)
    st.setdefault("ghost", None)
    st.setdefault("totals", fresh_totals())
    st.setdefault("history", [])
    st.setdefault("problem_at", 0)
    st.setdefault("problem_n", 0)
    st.setdefault("replay", None)
    st.setdefault("alerted", "")
    return st


def save_state(st):
    st["history"] = st["history"][-40:]
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=1)


def busy():
    """A trade or a waiting order exists: systems.py will not leave system 3 now."""
    st = load_state()
    return bool(st["pos"] or st["pend"])


def log_row(row):
    new = not os.path.exists(TRADE_LOG)
    with open(TRADE_LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["exit_time_ist", "mode", "side", "kind", "entry", "exit", "why", "btc", "pts", "usd_after_fee"])
        w.writerow(row)


# ============================ market data, TSI, EMA ============================
def delta_get(path, params=None, timeout=25):
    """Public Delta data (no account). Delta sometimes refuses a GitHub server for a moment (403 / 429 / 5xx): try again, then once through the
    fixed-IP proxy (if DELTA_PROXY is set), then once more directly. Returns the JSON."""
    plan = [None, None, "proxy", None] if T.PROXY_URL else [None, None, None]
    last = None
    for i, how in enumerate(plan):
        try:
            px = {"http": T.PROXY_URL, "https": T.PROXY_URL} if how == "proxy" else None
            r = requests.get(T.DATA_BASE + path, params=params, headers={"User-Agent": T.UA}, timeout=timeout, proxies=px)
            if r.status_code in (403, 429) or r.status_code >= 500:
                raise RuntimeError("Delta answered %d %s for %s%s" % (r.status_code, r.reason, path, " (via proxy)" if how == "proxy" else ""))
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
            print("delta_get try %d failed: %s" % (i + 1, str(e)[:120]), flush=True)
            if i < len(plan) - 1:
                time.sleep(min(2 * (i + 1), 5))
    raise RuntimeError(str(last)[:160])


def fetch_15m_long(n):
    now = int(time.time())
    out = {}
    end, left = now, n
    while left > 0:
        k = min(left, 1500)
        j = delta_get("/v2/history/candles", {"symbol": T.SYMBOL, "resolution": "15m", "start": str(end - k * B15), "end": str(end)})
        rows = j.get("result", []) if isinstance(j, dict) else j
        if not rows:
            break
        for x in rows:
            t = int(x["time"])
            if t + B15 <= now:
                out[t] = (t, float(x["open"]), float(x["high"]), float(x["low"]), float(x["close"]))
        end -= k * B15
        left -= k
    return [out[t] for t in sorted(out)]


def load_data(cfg):
    bars_needed = max(500, 4 * cfg["ema1"] + 100)
    c15 = fetch_15m_long(min(bars_needed * max(1, cfg["tf"] // 15), 12000))
    return T.aggregate(c15, cfg["tf"]), c15


def src_of(b, name):
    if name == "open":
        return b["o"]
    if name == "high":
        return b["h"]
    if name == "low":
        return b["l"]
    if name == "hl2":
        return (b["h"] + b["l"]) / 2
    if name == "hlc3":
        return (b["h"] + b["l"] + b["c"]) / 3
    if name == "ohlc4":
        return (b["o"] + b["h"] + b["l"] + b["c"]) / 4
    return b["c"]


def ema_list(values, n):
    """Pine ta.ema: starts from the first value, alpha = 2 / (n + 1)."""
    k = 2.0 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def indicators(bars, cfg):
    s = [src_of(b, cfg["source"]) for b in bars]
    pc = [s[i] - s[i - 1] for i in range(1, len(s))]
    if len(pc) < 2:
        return [None] * len(bars), [None] * len(bars), [None] * len(bars), [None] * len(bars)
    a = ema_list(ema_list(pc, cfg["tsi_long"]), cfg["tsi_short"])
    b = ema_list(ema_list([abs(x) for x in pc], cfg["tsi_long"]), cfg["tsi_short"])
    tsi = [100.0 * x / y if y else 0.0 for x, y in zip(a, b)]
    sg = ema_list(tsi, cfg["tsi_sig"])
    closes = [x["c"] for x in bars]
    e1 = ema_list(closes, cfg["ema1"])
    e2 = ema_list(closes, cfg["ema2"]) if cfg["ema2"] > 0 else [None] * len(bars)
    return [None] + tsi, [None] + sg, e1, e2


# ============================ how TradingView walks through a candle ============================
def path_of(b):
    if abs(b["h"] - b["o"]) < abs(b["o"] - b["l"]):
        return [b["o"], b["h"], b["l"], b["c"]]
    return [b["o"], b["l"], b["h"], b["c"]]


def hit(P, level, kind, start=0.0):
    """First moment (>= start) the path reaches level ('ge' = price >= level, 'le' = price <= level) -> (moment, price). A gap fills at the open price."""
    for i in range(3):
        if start >= i + 1:
            continue
        f0 = max(0.0, start - i)
        s, e = P[i], P[i + 1]
        s2 = s + (e - s) * f0
        if (s2 >= level) if kind == "ge" else (s2 <= level):
            return (i + f0, s2)
        if (e >= level) if kind == "ge" else (e <= level):
            frac = (level - s2) / (e - s2) if e != s2 else 1.0
            return (i + f0 + frac * (1 - f0), level)
    return None


def check_exit(pos, P, start=0.0):
    """-> (price, 'SL' | 'TP') or None. The stop wins a tie."""
    long_ = pos["side"] == 1
    sl = hit(P, pos["sl"], "le" if long_ else "ge", start) if pos.get("sl") is not None else None
    tp = hit(P, pos["tp"], "ge" if long_ else "le", start) if pos.get("tp") is not None else None
    if sl and (not tp or sl[0] <= tp[0]):
        return sl[1], "SL"
    if tp:
        return tp[1], "TP"
    return None


# ============================ stop loss and target (the Pine functions f_sl and f_tp) ============================
def cs_level(bars, k, side, ncandle):
    if side == 1:
        if ncandle == 1:
            return bars[k - 1]["l"] if k >= 1 else None
        return min(bars[k - 1]["l"], bars[k - 2]["l"]) if k >= 2 else None
    if ncandle == 1:
        return bars[k - 1]["h"] if k >= 1 else None
    return max(bars[k - 1]["h"], bars[k - 2]["h"]) if k >= 2 else None


def levels(cfg, pre, bars, k, side, entry):
    """(stop, target) for a trade at 'entry' decided on candle k, with the settings block that starts with prefix 'pre'."""
    mode, nc, pts = cfg[pre + "sl_mode"], cfg[pre + "candle"], cfg[pre + "sl_pts"]
    cs = cs_level(bars, k, side, nc)
    wrong = cs is None or (cs >= entry if side == 1 else cs <= entry)
    sl = (entry - side * pts) if (mode == "points" or wrong) else cs
    if not cfg[pre + "use_tp"]:
        return sl, None
    dist = cfg[pre + "tp_pts"] if cfg[pre + "tp_mode"] == "points" else abs(entry - sl) * cfg[pre + "rr"]
    return sl, entry + side * dist


def open_price(bars, k):
    """Price at the OPEN of the candle that follows signal candle k (this is where the trade enters). -> (price, exact)."""
    if k + 1 < len(bars):
        return bars[k + 1]["o"], True
    end = bars[k]["end"]
    try:
        rows = delta_get("/v2/history/candles", {"symbol": T.SYMBOL, "resolution": "1m", "start": str(end), "end": str(end + 240)}, 15).get("result", [])
        rows = sorted([x for x in rows if int(x["time"]) >= end], key=lambda x: int(x["time"]))
        if rows:
            return float(rows[0]["open"]), True
    except Exception as e:
        print("open price (1m) failed:", str(e)[:100], flush=True)
    try:
        res = delta_get("/v2/tickers/%s" % T.SYMBOL, None, 15).get("result", {})
        return float(res.get("mark_price") or res.get("close")), False
    except Exception as e:
        print("open price (ticker) failed:", str(e)[:100], flush=True)
    return bars[k]["c"], False


def qty_for(cfg, price, cv=LOT):
    n = math.floor(cfg["budget"] * cfg["lev"] / price / cv)
    return round(max(n, 1) * cv, 6)


def new_pos(cfg, side, price, sl, tp, kind, t, label="", flip=None):
    return {"side": side, "entry": price, "sl": sl, "tp": tp, "kind": kind, "qty": qty_for(cfg, price), "t": t, "label": label, "flip": flip}


def make_rec(pos, px, why, ts):
    return {"side": pos["side"], "kind": pos["kind"], "entry": pos["entry"], "exit": px, "why": why, "qty": pos["qty"],
            "t_in": pos["t"], "t_out": ts, "label": pos.get("label", ""), "real": bool(pos.get("real")), "ghost": bool(pos.get("ghost")), "replay": bool(pos.get("replay"))}


def book(st, rec):
    """Adds a finished trade to the totals, the history and the csv."""
    cfg = st["cfg"]
    pts = (rec["exit"] - rec["entry"]) * rec["side"]
    fee = (rec["entry"] + rec["exit"]) * rec["qty"] * cfg["fee"] / 100.0
    rec["pts"] = pts
    rec["usd"] = pts * rec["qty"] - fee
    t = st["totals"]
    t["closed"] += 1
    t["wins"] += 1 if rec["usd"] > 0 else 0
    t["pts"] += pts
    t["usd"] += rec["usd"]
    st["history"].append(rec)
    log_row([T.ist(rec["t_out"], "%Y-%m-%d %H:%M"), "REAL" if rec["real"] else "PAPER", "BUY" if rec["side"] == 1 else "SELL", rec["kind"],
             "%.1f" % rec["entry"], "%.1f" % rec["exit"], rec["why"], rec["qty"], "%.1f" % pts, "%.3f" % rec["usd"]])


def book_ghost(st, rec):
    """A finished GHOST trade (skipped, never traded): written to the csv and the history, NOT added to the totals."""
    cfg = st["cfg"]
    pts = (rec["exit"] - rec["entry"]) * rec["side"]
    fee = (rec["entry"] + rec["exit"]) * rec["qty"] * cfg["fee"] / 100.0
    rec["pts"] = pts
    rec["usd"] = pts * rec["qty"] - fee
    rec["ghost"] = True
    st["history"].append(rec)
    log_row([T.ist(rec["t_out"], "%Y-%m-%d %H:%M"), "GHOST", "BUY" if rec["side"] == 1 else "SELL", rec["kind"],
             "%.1f" % rec["entry"], "%.1f" % rec["exit"], rec["why"], rec["qty"], "%.1f" % pts, "%.3f" % rec["usd"]])


# ============================ one candle of the strategy ============================
def step(st, bars, tsi, sg, e1, k, opener=None):
    """Runs candle k. Returns the events in the order they happened: ('exit', rec) ('entry', pos+why) ('pend', dict) ('pend_cancel', dict)."""
    cfg = st["cfg"]
    b = bars[k]
    P = path_of(b)
    running = cfg["running"]
    real = st["mode"] == "real"
    ev = []
    pos, pend, cur = st["pos"], st["pend"], dict(st["cur"])
    exited = None
    exited_ext = False
    same_filled = flip_filled = False
    pend_used = pend
    flip_info = None

    touch = TOUCH_PAPER and st["mode"] == "paper"
    ext = st.get("ext_exit")                                   # a stop/target that the exchange filled between two candles
    if ext and ext["bar_end"] == b["end"]:
        exited, exited_ext = ext["rec"], True
    if ext and ext["bar_end"] <= b["end"]:
        st["ext_exit"] = None

    # 1) orders waiting from before: stop / target of the open trade, or the same-direction stop order
    if pos:
        r = check_exit(pos, P, 0.0) if (b["end"] > pos.get("skip_end", 0) and not touch) else None
        if r:
            exited = make_rec(pos, r[0], r[1], b["end"])
            ev.append(("exit", exited))
            if r[1] == "SL" and pos.get("flip"):
                flip_info = (pos["flip"]["long"], r[0])
            pos = None
    elif pend and not real and not touch:
        f = hit(P, pend["entry"], "ge" if pend["long"] else "le", 0.0)
        if f:
            pos = new_pos(cfg, 1 if pend["long"] else -1, f[1], pend["sl"], pend["tp"], "same", b["end"], "RE-ENTRY (same direction)")
            same_filled = True
            ev.append(("entry", dict(pos, why="the price came back to the original entry price")))
            r = check_exit(pos, P, f[0])
            if r:
                exited = make_rec(pos, r[0], r[1], b["end"])
                ev.append(("exit", exited))
                pos = None
            pend = None

    # 2) the strategy at the candle close
    ok = k >= 1 and tsi[k] is not None and tsi[k - 1] is not None
    buy = bool(ok and tsi[k - 1] <= sg[k - 1] and tsi[k] > sg[k])
    sell = bool(ok and tsi[k - 1] >= sg[k - 1] and tsi[k] < sg[k])
    rp = st.get("replay")
    if rp and rp.get("active"):                                # catch-up of an older trade: only the signal you gave is taken, then nothing until its cycle is over
        if b["t"] == rp["t"]:
            buy, sell = rp["side"] == 1, rp["side"] == -1
        elif pos is not None or pend is not None:
            buy = sell = False
    up = e1[k] is not None and b["c"] >= e1[k]
    down = e1[k] is not None and b["c"] < e1[k]
    can_enter = ((not cfg["hold"]) or pos is None) and not (pos and pos.get("ghost"))
    go_long_c = buy and down and cfg["bd_allow"] and can_enter and running
    go_long_n = buy and not down and can_enter and running
    go_short_c = sell and up and cfg["su_allow"] and can_enter and running
    go_short_n = sell and not up and can_enter and running
    go_long, go_short = go_long_n or go_long_c, go_short_n or go_short_c
    if (go_long and pos and pos["side"] == 1) or (go_short and pos and pos["side"] == -1):
        go_long = go_short = go_long_n = go_long_c = go_short_n = go_short_c = False
    go_new = go_long or go_short

    if flip_info:                                              # FLIP: the counter-trend trade was stopped, the opposite trade opens at the stop price
        fl_long, fl_px = flip_info
        side = 1 if fl_long else -1
        sl, tp = levels(cfg, "", bars, k, side, fl_px)
        pos = new_pos(cfg, side, fl_px, sl, tp, "flip", b["end"], "FLIP %s (after the stop loss)" % ("BUY" if fl_long else "SELL"))
        flip_filled = True
        ev.append(("entry", dict(pos, why="the counter-trend trade hit its stop loss, flipped at the stop price")))

    exit_now = exited is not None
    flat_now = exit_now and pos is None and not go_new
    sl_hit_flat = flat_now and exited["why"] == "SL"
    re_go = bool(cfg["re_on"] and sl_hit_flat and not cur["is_re"] and running)
    set_pend = bool(sl_hit_flat and cur["same_on"] and not cur["is_same"] and not same_filled and not re_go and running)
    cancel_same = bool(pend and (go_new or re_go or not running))

    if set_pend:
        pend = {"long": cur["long"], "entry": cur["entry"], "sl": cur["sl"], "tp": cur["tp"]}
        ev.append(("pend", dict(pend)))
    elif cancel_same:
        ev.append(("pend_cancel", dict(pend)))
        pend = None

    if go_new:
        side = 1 if go_long else -1
        if pos:                                                # hold is off: the opposite trade reverses the open one
            rec = make_rec(pos, (opener(k)[0] if opener else b["c"]), "reverse", b["end"])
            ev.append(("exit", rec))
            pos = None
        counter = go_long_c or go_short_c
        if counter:
            sl, tp = levels(cfg, "bd_" if go_long_c else "su_", bars, k, side, b["c"])
        else:
            sl, tp = levels(cfg, "", bars, k, side, b["c"])
        ep, exact = opener(k) if opener else (b["c"], True)
        flip = None
        if (go_long_c and cfg["flip_bd"]) or (go_short_c and cfg["flip_su"]):
            flip = {"long": not go_long_c, "stop": sl}
        trend = "UPTREND" if up else ("DOWNTREND" if down else "")
        name = ("BUY" if side == 1 else "SELL") + (" · %s" % trend if trend else "") + (" (counter-trend)" if counter else "")
        pos = new_pos(cfg, side, ep, sl, tp, "counter" if counter else "signal", b["end"], name, flip)
        pos["trend"] = trend
        pos["signal_price"] = b["c"]
        pos["approx"] = not exact
        if rp and rp.get("active") and b["t"] == rp["t"]:
            pos["replay"] = True
        same_on = cfg["re_buy_up"] if go_long_n else (cfg["re_sell_dn"] if go_short_n else False)
        cur = {"entry": ep, "sl": sl, "tp": tp, "long": side == 1, "is_re": False, "same_on": bool(same_on), "is_same": False}
        ev.append(("entry", dict(pos, why="TSI crossed %s" % ("up (BUY)" if side == 1 else "down (SELL)"))))
    elif re_go:
        side = -1 if cur["long"] else 1
        sl, tp = levels(cfg, "re_", bars, k, side, b["c"])
        ep, exact = opener(k) if opener else (b["c"], True)
        pos = new_pos(cfg, side, ep, sl, tp, "re", b["end"], "RE-ENTRY %s (reverse after the stop loss)" % ("BUY" if side == 1 else "SELL"))
        pos["signal_price"] = b["c"]
        pos["approx"] = not exact
        cur = {"entry": ep, "sl": sl, "tp": tp, "long": side == 1, "is_re": True, "same_on": False, "is_same": cur["is_same"]}
        ev.append(("entry", dict(pos, why="the stop loss was hit, trade in the opposite direction")))
    elif same_filled:
        cur = {"entry": pend_used["entry"], "sl": pend_used["sl"], "tp": pend_used["tp"], "long": pend_used["long"],
               "is_re": True, "same_on": cur["same_on"], "is_same": True}
    elif flip_filled:
        cur = {"entry": pos["entry"], "sl": pos["sl"], "tp": pos["tp"], "long": pos["side"] == 1, "is_re": True, "same_on": False, "is_same": cur["is_same"]}

    st["pos"], st["pend"], st["cur"] = pos, pend, cur
    if rp and rp.get("active") and pos is None and pend is None and b["t"] > rp["t"] and not st.get("ext_exit"):
        rp["active"] = False                                   # the cycle of the caught-up trade is over: normal signals again
    for name, d in ev:
        if name == "exit" and not d.get("t_out"):
            d["t_out"] = b["end"]
    return ev, exited_ext


# ============================ real orders on Delta (only in real mode) ============================
def real_ctx(api):
    pid, cv, tick = api.product()
    return pid, cv, tick


def order_filled_price(api, oid):
    return H.order_done(api, oid)


def entry_stop_order(api, side_w, size, stop_price):
    """Stop-market order that OPENS or REVERSES a position (not reduce-only): the flip (size 2n at the stop price) and the same-direction re-entry."""
    if H.PAUSED:
        raise RuntimeError("BOT_PAUSE is 1: watch only, no order sent")
    payload = {"product_symbol": T.SYMBOL, "size": int(size), "side": side_w, "order_type": "market_order",
               "stop_order_type": "stop_loss_order", "stop_price": "%.1f" % stop_price, "stop_trigger_method": "mark_price",
               "client_order_id": "e%d" % int(time.time() * 1000)}
    return api.request("POST", "/v2/orders", payload=payload)


def place_protection(api, pos, tick):
    """Exchange stop loss + target for the open real position. With a flip the stop is a stop-AND-REVERSE (size 2n, not reduce-only)."""
    r = pos["real"]
    n = r["n"]
    close_w = "sell" if pos["side"] == 1 else "buy"
    if pos["sl"] is not None:
        if pos.get("flip"):
            resp = entry_stop_order(api, close_w, 2 * n, T.round_tick(pos["sl"], tick))
            r["sl_rev"] = True
        else:
            resp = api.stop_order(close_w, n, T.round_tick(pos["sl"], tick))
        r["sl_id"] = (resp.get("result", {}) or {}).get("id")
    if pos["tp"] is not None:
        resp = api.target_order(close_w, n, T.round_tick(pos["tp"], tick))
        r["tp_id"] = (resp.get("result", {}) or {}).get("id")


def real_open(api, st, pos, b_end):
    """Market entry + exchange stop loss + exchange target. Returns lines for the message. Raises on any problem."""
    cfg = st["cfg"]
    pid, cv, tick = real_ctx(api)
    n = max(int(round(pos["qty"] / cv)), 1)
    price = pos["entry"]
    free, _tot = api.available(T.WALLET_ASSET)
    need = n * price * cv * T.fx() / cfg["lev"]
    if free < need * (1 + T.MARGIN_BUFFER):
        raise RuntimeError("free balance %.4f %s is below the margin needed (about %.4f). No order placed." % (free, T.WALLET_ASSET, need))
    api.set_leverage(pid, cfg["lev"])
    got = api.get_leverage(pid)
    if abs(got - cfg["lev"]) > 1e-9:
        raise RuntimeError("leverage on Delta is %gx, expected %gx. No order placed." % (got, cfg["lev"]))
    side_w = "buy" if pos["side"] == 1 else "sell"
    resp = api.order(side_w, n)
    size = T.wait_position(api, pid, lambda s: s != 0)
    if not size:
        raise T.Halt("Order sent but no position appeared. Check the Delta account.")
    if abs(size) != n or (size > 0) != (pos["side"] == 1):
        raise T.Halt("Unexpected position %g after ordering %d. Check the Delta account." % (size, n))
    _s, raw = api.position(pid)
    fill = float(raw.get("entry_price") or T.fill_price(resp, price))
    pos.setdefault("signal_price", pos["entry"])
    pos["planned"] = pos["entry"]
    pos["entry"] = fill
    pos["real"] = {"n": n, "cv": cv, "sl_id": None, "tp_id": None, "pid": pid}
    lines = []
    close_w = "sell" if pos["side"] == 1 else "buy"
    bad = (pos["side"] == 1 and pos["sl"] is not None and pos["sl"] >= fill) or (pos["side"] == -1 and pos["sl"] is not None and pos["sl"] <= fill)
    if bad:
        T.close_position(api, pid, size, fill)
        raise RuntimeError("the stop loss %.1f is on the wrong side of the fill %.1f. The trade was closed again." % (pos["sl"], fill))
    place_protection(api, pos, tick)
    return lines


def real_cancel(api, pos):
    r = (pos or {}).get("real") or {}
    for name in ("sl_id", "tp_id"):
        if r.get(name):
            try:
                api.cancel(r[name], r["pid"])
            except Exception as e:
                print("cancel %s failed: %s" % (name, str(e)[:120]), flush=True)
            r[name] = None


def real_close(api, pos, hint):
    """Closes the real position (reduce-only market) and cancels its orders. Returns (price, why_override)."""
    r = pos["real"]
    size, _raw = api.position(r["pid"])
    if size != 0 and (size > 0) != (pos["side"] == 1):
        raise T.Halt("Delta shows the OPPOSITE position (%g contract(s)) to what the strategy expects. I did not touch it. Check Delta." % size)
    tp_px = order_filled_price(api, r.get("tp_id"))
    sl_px = order_filled_price(api, r.get("sl_id"))
    if size == 0:
        real_cancel(api, pos)
        if tp_px is not None:
            return tp_px, "TP"
        if sl_px is not None:
            return sl_px, "SL"
        return hint, None
    real_cancel(api, pos)
    return T.close_position(api, r["pid"], size, hint), None


def real_events(api, st, ev, b):
    """Turns the events of one candle into real orders. Keeps the order of the events."""
    cfg = st["cfg"]
    out = []
    held = dict(st["pos"]) if st["pos"] else None
    for name, d in ev:
        if name == "exit":
            pos_for = d.pop("_pos", None) or st.get("_last_pos")
            if pos_for and pos_for.get("real"):
                try:
                    px, why = real_close(api, pos_for, d["exit"])
                    d["exit"] = px
                    if why:
                        d["why"] = why
                    d["real"] = True
                    d["entry"] = pos_for["entry"]
                except T.Halt:
                    raise
                except Exception as e:
                    H.send("❌ Could not close the real trade: %s\nCheck Delta now. System 3 is STOPPED." % str(e)[:250])
                    cfg["running"] = False
        elif name == "entry":
            age = time.time() - b["end"]
            p = st["pos"]
            if d["kind"] in ("signal", "counter") and age > MAX_ENTRY_AGE:
                make_ghost(st, p, "the signal was %d minutes old when the bot saw it (limit %d minutes)" % (age // 60, MAX_ENTRY_AGE // 60))
                continue
            if d["kind"] in ("flip", "re") and st.get("ghost"):          # follow-up of a skipped (ghost) trade
                if not cfg["running"]:
                    st["pos"] = None
                    continue
                ok, why_not = late_ok(api, st, p)
                if not ok:
                    make_ghost(st, p, why_not)
                    continue
            try:
                real_open(api, st, p, b["end"])
                d.update({"entry": p["entry"], "real": p["real"], "signal_price": p.get("signal_price")})
                st["ghost"] = None
            except Exception as e:
                halted = isinstance(e, T.Halt)
                left = False
                try:
                    size, _raw = api.position(real_ctx(api)[0])
                    if size:
                        T.close_position(api, real_ctx(api)[0], size, d["entry"])
                except Exception as e2:
                    left = True
                    print("cleanup failed:", str(e2)[:100], flush=True)
                if halted or left:
                    st["pos"] = None
                    cfg["running"] = False
                    H.send("❌ REAL TRADE NOT OPENED: %s\nSystem 3 is STOPPED. Check Delta, then type start." % str(e)[:300])
                else:
                    make_ghost(st, p, "the order could not be placed: %s" % str(e)[:200])
                continue
        elif name == "pend":
            try:
                late = real_place_pend(api, st, d, b)
            except Exception as e:
                st["pend"] = None
                H.send("❌ The waiting re-entry order could not be placed: %s" % str(e)[:250])
                continue
            if late:
                out.append(("entry", late))
            continue
        elif name == "pend_cancel":
            if d.get("order_id"):
                try:
                    api.cancel(d["order_id"], real_ctx(api)[0])
                except Exception as e:
                    print("cancel re-entry order failed:", str(e)[:120], flush=True)
        out.append((name, d))
    return out


def real_place_pend(api, st, d, b):
    """Same-direction re-entry on the exchange: a stop-market order at the original entry price (buy stop for a long). If the price has already
    come back to that level, the trade is taken at market now. Returns an entry event (dict) in that case, else None."""
    cfg = st["cfg"]
    pid, cv, tick = real_ctx(api)
    n = max(int(round(qty_for(cfg, d["entry"], cv) / cv)), 1)
    last = api.last_price()
    long_ = d["long"]
    if (last >= d["entry"]) if long_ else (last <= d["entry"]):
        side = 1 if long_ else -1
        pos = new_pos(cfg, side, last, d["sl"], d["tp"], "same", b["end"], "RE-ENTRY (same direction)")
        real_open(api, st, pos, b["end"])
        st["pend"] = None
        st["pos"] = pos
        st["cur"] = {"entry": d["entry"], "sl": d["sl"], "tp": d["tp"], "long": long_, "is_re": True, "same_on": st["cur"]["same_on"], "is_same": True}
        return dict(pos, why="the price had already come back to the original entry price (taken at market)")
    free, _tot = api.available(T.WALLET_ASSET)
    need = n * d["entry"] * cv * T.fx() / cfg["lev"]
    if free < need * (1 + T.MARGIN_BUFFER):
        raise RuntimeError("free balance %.4f %s is below the margin needed (about %.4f)" % (free, T.WALLET_ASSET, need))
    api.set_leverage(pid, cfg["lev"])
    resp = entry_stop_order(api, "buy" if long_ else "sell", n, T.round_tick(d["entry"], tick))
    oid = (resp.get("result", {}) or {}).get("id")
    d["order_id"] = oid
    d["n"] = n
    st["pend"]["order_id"] = oid
    st["pend"]["n"] = n
    return None


def real_flip_fill(api, st, data, raw, now):
    """The exchange stop-and-reverse order filled: the counter-trend trade is closed at its stop and the opposite trade is already open."""
    cfg = st["cfg"]
    bars = data[0]
    pos = st["pos"]
    r = pos["real"]
    pid, cv, tick = real_ctx(api)
    sl_px = order_filled_price(api, r.get("sl_id")) or pos["sl"]
    real_cancel(api, pos)
    rec = make_rec(pos, sl_px, "SL", int(now))
    rec["real"] = True
    book(st, rec)
    H.send(exit_text(st, rec))
    side = -pos["side"]
    entry = float(raw.get("entry_price") or sl_px)
    sl, tp = levels(cfg, "", bars, len(bars), side, entry)
    fl = new_pos(cfg, side, entry, sl, tp, "flip", int(now), "FLIP %s (after the stop loss)" % ("BUY" if side == 1 else "SELL"))
    fl["qty"] = r["n"] * cv
    fl["real"] = {"n": r["n"], "cv": cv, "sl_id": None, "tp_id": None, "pid": pid}
    bar = cfg["tf"] * 60
    fl["skip_end"] = (int(now) // bar + 1) * bar
    st["pos"] = fl
    st["cur"] = {"entry": entry, "sl": sl, "tp": tp, "long": side == 1, "is_re": True, "same_on": False, "is_same": st["cur"]["is_same"]}
    warn = ""
    try:
        place_protection(api, fl, tick)
    except Exception as e:
        warn = "\n⚠️ The stop loss / target of the flip trade could NOT be placed (%s). Place them by hand or type exit." % str(e)[:150]
    tsi, sg, e1, e2 = data[1], data[2], data[3], data[4]
    txt = entry_text(st, fl, "the counter-trend trade hit its stop loss, flipped at the stop price", bars[-1], tsi[-1], sg[-1], e1[-1]) + warn
    H.card(txt, None)


def real_same_fill_check(api, st, data, now):
    """The waiting stop-entry order of the same-direction re-entry: filled (the position exists) or gone."""
    cfg = st["cfg"]
    p = st["pend"]
    pid, cv, tick = real_ctx(api)
    size, raw = api.position(pid)
    long_ = p["long"]
    if size != 0 and (size > 0) == long_:
        entry = float(raw.get("entry_price") or p["entry"])
        pos = new_pos(cfg, 1 if long_ else -1, entry, p["sl"], p["tp"], "same", int(now), "RE-ENTRY (same direction)")
        pos["qty"] = abs(size) * cv
        pos["real"] = {"n": int(abs(size)), "cv": cv, "sl_id": None, "tp_id": None, "pid": pid}
        st["pend"] = None
        st["pos"] = pos
        st["cur"] = {"entry": p["entry"], "sl": p["sl"], "tp": p["tp"], "long": long_, "is_re": True, "same_on": st["cur"]["same_on"], "is_same": True}
        warn = ""
        try:
            place_protection(api, pos, tick)
        except Exception as e:
            warn = "\n⚠️ The stop loss / target could NOT be placed (%s). Place them by hand or type exit." % str(e)[:150]
        bars, tsi, sg, e1 = data[0], data[1], data[2], data[3]
        H.card(entry_text(st, pos, "the price came back to the original entry price", bars[-1], tsi[-1], sg[-1], e1[-1]) + warn, None)
        return
    try:
        state = str(api.order_info(p["order_id"]).get("state", "")).lower()
    except Exception:
        return
    if state in ("cancelled", "canceled", "rejected"):
        st["pend"] = None
        H.send("⚠️ The waiting re-entry order was cancelled on Delta. The strategy dropped it.")


# ============================ ghost trades (a trade that was skipped is followed in the background) ============================
def make_ghost(st, pos, reason):
    """The real order was not placed. The trade is kept as a GHOST: simulated in the background with its planned entry, stop loss and target,
    no new signal is taken while it lives, and its flip / re-entry is done for real when it ends."""
    if not pos:
        return
    pos.pop("real", None)
    pos["ghost"] = True
    pos["watch_t"] = pos["t"]
    st["pos"] = pos
    st["ghost"] = {"since": int(time.time()), "label": pos.get("label", "")}
    cfg = st["cfg"]
    follow = []
    if pos.get("flip"):
        follow.append("the FLIP")
    if cfg["re_on"] and not st["cur"]["is_re"]:
        follow.append("the reverse re-entry")
    if st["cur"].get("same_on") and not st["cur"].get("is_same"):
        follow.append("the same-direction re-entry")
    lines = ["👻 TRADE SKIPPED · followed in the background", LINE,
             "%s · %s" % (pos["label"], T.ist(pos["t"], "%d %b %H:%M")),
             "Why: %s" % reason,
             "Planned entry %s · stop %s · target %s" % (n1(pos["entry"]), n1(pos["sl"]) if pos["sl"] is not None else "none", n1(pos["tp"]) if pos["tp"] is not None else "none"),
             "No late entry. No new signal is taken until this trade is finished.",
             ("When its stop loss is hit: %s will be done for real." % " / ".join(follow)) if follow else "When it ends, new signals are taken again."]
    H.send("\n".join(lines))


def late_ok(api, st, pos):
    """A follow-up (flip / re-entry) of a ghost trade: may it be opened for real now? -> (True, None) or (False, reason)."""
    cfg = st["cfg"]
    if cfg["late_mode"] == "any":
        return True, None
    try:
        last = api.last_price()
    except Exception as e:
        return False, "the price could not be read (%s)" % str(e)[:80]
    lim = abs(pos["entry"] - pos["sl"]) * cfg["late_pct"] / 100.0 if pos.get("sl") is not None else 0.0
    off = abs(last - pos["entry"])
    if off <= lim:
        return True, None
    return False, "the price is %s now, %s points away from the planned %s (limit %s points = %g%% of the stop distance)" % (
        n1(last), n1(off), n1(pos["entry"]), n1(lim), cfg["late_pct"])


def fetch_1m(start, end):
    """Finished 1-minute candles from start to end (epoch seconds) -> [(t, o, h, l, c)]."""
    out = {}
    now = time.time()
    a = int(start)
    while a < end:
        z = min(end, a + 1400 * 60)
        j = delta_get("/v2/history/candles", {"symbol": T.SYMBOL, "resolution": "1m", "start": str(a), "end": str(z)}, 20)
        for x in (j.get("result", []) if isinstance(j, dict) else j):
            t = int(x["time"])
            if t + 60 <= now:
                out[t] = (t, float(x["open"]), float(x["high"]), float(x["low"]), float(x["close"]))
        a = z
    return [out[t] for t in sorted(out)]


def follow_possible(cfg, cur, pos):
    return bool(cfg["running"] and (pos.get("flip") or (cfg["re_on"] and not cur["is_re"]) or (cur.get("same_on") and not cur.get("is_same"))))


def ghost_flip(api, st, data, pos, fl_px, t_exit, now):
    """The ghost trade hit its stop loss and it has a flip: the opposite trade starts at the stop price, for real if the price is still near."""
    cfg = st["cfg"]
    bars = data[0]
    side = -pos["side"]
    sl, tp = levels(cfg, "", bars, len(bars), side, fl_px)
    fl = new_pos(cfg, side, fl_px, sl, tp, "flip", int(t_exit), "FLIP %s (after the stop loss)" % ("BUY" if side == 1 else "SELL"))
    bar = cfg["tf"] * 60
    fl["skip_end"] = (int(t_exit) // bar + 1) * bar
    st["cur"] = {"entry": fl_px, "sl": sl, "tp": tp, "long": side == 1, "is_re": True, "same_on": False, "is_same": st["cur"]["is_same"]}
    st["pos"] = fl
    ok, why_not = late_ok(api, st, fl)
    if ok:
        try:
            real_open(api, st, fl, int(now))
            fl.pop("signal_price", None)
            st["ghost"] = None
            tsi, sg, e1 = data[1], data[2], data[3]
            H.card(entry_text(st, fl, "the skipped counter-trend trade hit its stop loss: the flip is taken for real", bars[-1], tsi[-1], sg[-1], e1[-1]), None)
            return
        except T.Halt:
            raise
        except Exception as e:
            try:
                size, _raw = api.position(real_ctx(api)[0])
                if size:
                    T.close_position(api, real_ctx(api)[0], size, fl_px)
            except Exception as e2:
                raise T.Halt("The flip order failed (%s) and Delta may hold a position (%s). Check Delta." % (str(e)[:100], str(e2)[:100]))
            fl.pop("real", None)
            why_not = "the order could not be placed: %s" % str(e)[:200]
    make_ghost(st, fl, why_not)
    fl["watch_t"] = int(t_exit)


def ghost_watch(api, st, data, now):
    """Every run: did the price touch the stop loss / target of the ghost trade? Then it ends right there (not at the candle close)."""
    pos = st["pos"]
    if not (pos and pos.get("ghost")):
        return
    cfg = st["cfg"]
    t0 = int(pos.get("watch_t", pos["t"]))
    t0 -= t0 % 60
    try:
        cs = fetch_1m(t0, int(now))
    except Exception as e:
        print("ghost candles failed:", str(e)[:100], flush=True)
        cs = []
    found = None
    for c in cs:
        if c[0] < t0:
            continue
        r = check_exit(pos, path_of({"o": c[1], "h": c[2], "l": c[3], "c": c[4]}), 0.0)
        if r:
            found = (r[0], r[1], c[0] + 60, c[0])
            break
    if not found:
        try:
            lp = api.last_price()
            r = check_exit(pos, [lp] * 4, 0.0)
            if r:
                found = (pos["sl"] if r[1] == "SL" else pos["tp"], r[1], int(now), int(now))
        except Exception as e:
            print("ghost price failed:", str(e)[:100], flush=True)
    if not found:
        pos["watch_t"] = (cs[-1][0] + 60) if cs else t0
        return
    px, why, t_exit, t_bar = found
    rec = make_rec(pos, px, why, int(t_exit))
    rec["ghost"] = True
    book_ghost(st, rec)
    H.send(exit_text(st, rec))
    cur = st["cur"]
    st["pos"] = None
    bar = cfg["tf"] * 60
    if why == "SL" and pos.get("flip") and cfg["running"]:
        ghost_flip(api, st, data, pos, px, t_exit, now)
        return
    kind, obj, ncur = build_followup(cfg, cur, data[0], pos, rec, int(t_exit))
    if kind is None:
        st["ghost"] = None
        H.send("👻 The skipped trade is finished. The cycle is complete. New signals are taken again.")
        return
    st["cur"] = ncur
    if kind in ("flip", "re"):
        st["pos"] = obj
        ev = [("entry", dict(obj, why="the skipped trade hit its stop loss, trade in the opposite direction"))]
    else:
        st["pend"] = obj
        ev = [("pend", dict(obj))]
    out = real_events(api, st, ev, {"end": int(t_exit)})
    send_events(st, out, data, len(data[0]) - 1)


def ghost_housekeeping(st):
    g = st.get("ghost")
    if not g:
        return
    pos = st["pos"]
    if pos and pos.get("real"):
        st["ghost"] = None                      # a real trade took over: the normal rules apply again
        return
    if pos or st["pend"] or st.get("ext_exit"):
        return
    st["ghost"] = None
    H.send("👻 The skipped trade and its follow-ups are finished. The cycle is complete. New signals are taken again.")


def real_reconcile(api, st, data, c15, now):
    """The exchange wins: stops/targets filled between two candles, the flip and the re-entry order are handled here."""
    pos = st["pos"]
    if st["pend"] and st["pend"].get("order_id") and not pos:
        real_same_fill_check(api, st, data, now)
        return
    if not (pos and pos.get("real")):
        return
    pid = pos["real"]["pid"]
    size, raw = api.position(pid)
    if size != 0:
        same_side = (size > 0) == (pos["side"] == 1)
        if same_side and int(abs(size)) == int(pos["real"]["n"]):
            return
        if (not same_side) and int(abs(size)) == int(pos["real"]["n"]) and pos["real"].get("sl_rev") and pos.get("flip"):
            real_flip_fill(api, st, data, raw, now)
            return
        if st["alerted"] != "size%s" % size:
            st["alerted"] = "size%s" % size
            H.send("⚠️ Delta shows %g contract(s), the strategy expects %d. I do not touch it. Check Delta." % (size, pos["real"]["n"]))
        return
    px, why = None, None
    tp_px = order_filled_price(api, pos["real"].get("tp_id"))
    sl_px = order_filled_price(api, pos["real"].get("sl_id"))
    if tp_px is not None:
        px, why = tp_px, "TP"
    elif sl_px is not None:
        px, why = sl_px, "SL"
    else:
        since = [c for c in c15 if c[0] >= pos["t"] - pos["t"] % B15]
        hit_sl = pos.get("sl") is not None and bool(since) and ((pos["side"] == 1 and min(c[3] for c in since) <= pos["sl"]) or
                                                                  (pos["side"] == -1 and max(c[2] for c in since) >= pos["sl"]))
        hit_tp = pos.get("tp") is not None and bool(since) and ((pos["side"] == 1 and max(c[2] for c in since) >= pos["tp"]) or
                                                                  (pos["side"] == -1 and min(c[3] for c in since) <= pos["tp"]))
        if hit_sl and not hit_tp:
            px, why = pos["sl"], "SL"
        elif hit_tp and not hit_sl:
            px, why = pos["tp"], "TP"
        else:
            px, why = c15[-1][4], "closed outside the bot"
    real_cancel(api, pos)                      # also removes a leftover stop-and-reverse order, so it can never open a new trade
    rec = make_rec(pos, px, why, int(now))
    rec["real"] = True
    book(st, rec)
    st["pos"] = None
    H.send(exit_text(st, rec))
    real_followups(api, st, data, rec, pos, int(now))


def real_followups(api, st, data, rec, pos, t):
    """A trade was closed by its stop loss: the reverse re-entry / waiting same-direction order starts NOW (not at the candle close)."""
    kind, obj, ncur = build_followup(st["cfg"], st["cur"], data[0], pos, rec, t)
    if kind is None:
        return
    st["cur"] = ncur
    if kind in ("flip", "re"):
        st["pos"] = obj
        ev = [("entry", dict(obj, why="the stop loss was hit, " + ("flipped at the stop price" if kind == "flip" else "trade in the opposite direction")))]
    else:
        st["pend"] = obj
        ev = [("pend", dict(obj))]
    out = real_events(api, st, ev, {"end": int(t)})
    send_events(st, out, data, len(data[0]) - 1)


# ============================ chart ============================
def render(bars, tsi, sg, e1, e2, k, lines, title, mark=None):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception as e:
        print("no chart:", str(e)[:80], flush=True)
        return None
    try:
        lo_i = max(0, k + 1 - CHART_CANDLES)
        bb = bars[lo_i:k + 1]
        n = len(bb)
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(13, 8), gridspec_kw={"height_ratios": [3, 1.3]}, sharex=True)
        fig.patch.set_facecolor("#10151c")
        for a in (a1, a2):
            a.set_facecolor("#10151c")
            a.tick_params(colors="#9aa5b1")
            for s in a.spines.values():
                s.set_color("#2a3441")
        lo, hi = min(x["l"] for x in bb), max(x["h"] for x in bb)
        for j, x in enumerate(bb):
            col = "#26a69a" if x["c"] >= x["o"] else "#ef5350"
            a1.plot([j, j], [x["l"], x["h"]], color=col, lw=1)
            a1.add_patch(Rectangle((j - 0.35, min(x["o"], x["c"])), 0.7, max(abs(x["c"] - x["o"]), (hi - lo) * 0.002), color=col))
        for series, colr, nm in ((e1, "#ff9800", "EMA 1"), (e2, "#00e5ff", "EMA 2")):
            ys = [series[lo_i + j] for j in range(n)] if series else []
            if ys and all(v is not None for v in ys):
                a1.plot(range(n), ys, color=colr, lw=1.6, label="%s %.1f" % (nm, ys[-1]))
                lo, hi = min(lo, min(ys)), max(hi, max(ys))
        for price, text, col in lines:
            a1.axhline(price, color=col, ls="--", lw=1)
            a1.text(n - 0.4, price, " %s %.1f" % (text, price), color=col, va="bottom", ha="right", fontsize=9)
            lo, hi = min(lo, price), max(hi, price)
        if mark is not None and lo_i <= mark <= k:
            a1.axvspan(mark - lo_i - 0.5, mark - lo_i + 0.5, color="#ffd54f", alpha=0.18, lw=0)
            a2.axvspan(mark - lo_i - 0.5, mark - lo_i + 0.5, color="#ffd54f", alpha=0.18, lw=0)
        pad = (hi - lo) * 0.06
        a1.set_ylim(lo - pad, hi + pad)
        a1.set_xlim(-1, n)
        a1.set_title(title, color="#e6edf3", fontsize=11)
        a1.grid(color="#1c2530", lw=0.5)
        if a1.get_legend_handles_labels()[0]:
            a1.legend(loc="upper left", fontsize=8, facecolor="#10151c", edgecolor="#2a3441", labelcolor="#e6edf3")
        xs = [j for j in range(n) if tsi[lo_i + j] is not None]
        a2.plot(xs, [tsi[lo_i + j] for j in xs], color="#2962ff", lw=1.5, label="TSI")
        a2.plot(xs, [sg[lo_i + j] for j in xs], color="#ff6d00", lw=1.2, label="Signal")
        a2.axhline(0, color="#9aa5b1", lw=0.8)
        a2.legend(loc="upper left", fontsize=8, ncol=2, facecolor="#10151c", edgecolor="#2a3441", labelcolor="#e6edf3")
        ticks = list(range(0, n, 10))
        a2.set_xticks(ticks)
        a2.set_xticklabels([T.ist(bb[j]["t"], "%d %H:%M") for j in ticks], fontsize=8)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=100, bbox_inches="tight", facecolor=fig.get_facecolor())
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print("chart problem:", str(e)[:150], flush=True)
        return None


# ============================ messages ============================
def n1(x):
    return H.num(x, 1)


def pts_txt(v):
    r = int(round(v))
    return ("+%d" % r) if r > 0 else str(r)


def usd_txt(v):
    return "%s$%s" % ("-" if v < 0 else "+", H.num(abs(v), 2))


def mode_tag(st):
    return "💰 REAL" if st["mode"] == "real" else "📝 PAPER"


def totals_line(st):
    t = st["totals"]
    wr = (100.0 * t["wins"] / t["closed"]) if t["closed"] else 0.0
    return "📊 Total: %d trade(s) · %d win (%.0f%%) · %s pts · %s" % (t["closed"], t["wins"], wr, pts_txt(t["pts"]), usd_txt(t["usd"]))


def entry_text(st, pos, why, b, tsi_v, sig_v, e1_v):
    cfg = st["cfg"]
    head = "🟢" if pos["side"] == 1 else "🔴"
    lines = ["%s %s · %s · %s" % (head, pos["label"], tf_word(cfg["tf"]), T.ist(pos["t"], "%d %b %H:%M")), LINE,
             "%s · %s" % ("💰 REAL TRADE" if pos.get("real") else "📝 Paper trade", why)]
    if pos.get("signal_price") is not None:
        lines.append("Entry   %s  (open of the next candle%s)" % (n1(pos["entry"]), ", price approximated" if pos.get("approx") else ""))
        lines.append("Signal candle close %s · stop and target are measured from it" % n1(pos["signal_price"]))
    else:
        lines.append("Entry   %s" % n1(pos["entry"]))
    lines.append("Stop    %s  (%.0f pts)" % (n1(pos["sl"]), abs(pos["entry"] - pos["sl"])) if pos["sl"] is not None else "Stop    none")
    lines.append("Target  %s  (%.0f pts)" % (n1(pos["tp"]), abs(pos["tp"] - pos["entry"])) if pos["tp"] is not None else "Target  none")
    margin = pos["qty"] * pos["entry"] / cfg["lev"]
    lines.append("Size    %s BTC · margin ≈ $%s (%gx)" % (pos["qty"], H.num(margin, 2), cfg["lev"]))
    if e1_v is not None and pos["kind"] in ("signal", "counter"):
        lines.append("Trend   close %s EMA %d (%s)" % ("above" if b["c"] >= e1_v else "below", cfg["ema1"], n1(e1_v)))
    if tsi_v is not None and pos["kind"] in ("signal", "counter", "re"):
        lines.append("TSI %.2f · signal %.2f" % (tsi_v, sig_v))
    if pos.get("flip"):
        lines.append("🔁 Flip ON: if the stop is hit this becomes a %s at %s" % ("BUY" if pos["flip"]["long"] else "SELL", n1(pos["flip"]["stop"])))
    if pos["kind"] in ("signal", "counter", "re", "flip", "same") and pos.get("t"):
        delay = time.time() - pos["t"]
        what = "the candle close" if pos["kind"] in ("signal", "counter") else "the touch"
        if 0 <= delay <= 900:
            lines.append("⏱ taken %d s after %s" % (delay, what))
        elif delay > 900:
            lines.append("⏱ catching up (%d min after %s)" % (delay // 60, what))
    return "\n".join(lines)


def exit_text(st, rec):
    why = {"SL": "STOP LOSS HIT", "TP": "TARGET HIT", "reverse": "CLOSED (opposite signal)", "manual": "CLOSED BY YOU"}.get(rec["why"], rec["why"].upper())
    icon = "👻" if rec.get("ghost") else ("✅" if rec["usd"] > 0 else "❌")
    return "\n".join(["%s %s · %s · %s" % (icon, why, "BUY" if rec["side"] == 1 else "SELL", T.ist(rec["t_out"], "%d %b %H:%M")), LINE,
                      "%s" % ("💰 REAL TRADE" if rec.get("real") else ("👻 GHOST trade (skipped, never traded)" if rec.get("ghost") else ("📝 Paper trade (catch-up of the older signal)" if rec.get("replay") else "📝 Paper trade"))),
                      "Entry %s → Exit %s" % (n1(rec["entry"]), n1(rec["exit"])),
                      "Result %s pts · %s after fees (%s BTC)" % (pts_txt(rec["pts"]), usd_txt(rec["usd"]), rec["qty"]),
                      "Not counted in your totals." if rec.get("ghost") else totals_line(st)])


def pend_text(d):
    return "\n".join(["⏳ RE-ENTRY WAITING (same direction)", LINE,
                      "Stop loss hit. If the price comes back to %s the %s is taken again." % (n1(d["entry"]), "BUY" if d["long"] else "SELL"),
                      "Same stop %s · target %s" % (n1(d["sl"]), n1(d["tp"]) if d["tp"] is not None else "none"),
                      "A new TSI crossover cancels it."])


def help_texts(st):
    cfg = st["cfg"]
    msgs, cur = [], ["📖 CODES · number, space, value   (example:  10 150)\nThe [value] is the one now set.", LINE]
    for g, rows in GROUPS:
        part = ["", g]
        for (num, key, label, kind, default, extra) in rows:
            sfx = ""
            if kind == "choice" and key not in ("source",):
                sfx = "  (%s)" % " / ".join(str(c) for c in extra)
            part.append("%d · %s [%s]%s" % (num, label, show_val(cfg[key]), sfx))
        if len("\n".join(cur + part)) > 3300:
            msgs.append("\n".join(cur))
            cur = []
        cur += part
    cur += ["", LINE, "start · stop · exit · status", "settings · trades · defaults · reset", "real · confirm · paper   (real = real money on Delta)",
            "replay 5 dec 22:30 buy  (catch up an older signal candle: date, the candle's open time in IST, buy or sell)",
            "system 1 / system 2 / system 3"]
    msgs.append("\n".join(cur))
    return msgs


def settings_text(st):
    c = st["cfg"]

    def sl_t(p):
        return ("previous %s" % ("candle" if c[p + "candle"] == 1 else "2 candles")) if c[p + "sl_mode"] == "candle" else "%g points" % c[p + "sl_pts"]

    def tp_t(p):
        return "off" if not c[p + "use_tp"] else ("%g points" % c[p + "tp_pts"] if c[p + "tp_mode"] == "points" else "Risk:Reward %g" % c[p + "rr"])

    oo = lambda v: "ON" if v else "OFF"
    return "\n".join([
        "⚙️ SYSTEM 3 · TSI + EMA trend · %s · %s" % ("RUNNING" if c["running"] else "STOPPED", "REAL MONEY" if st["mode"] == "real" else "paper"), LINE,
        "TSI %d / %d / %d · source %s · candle %s" % (c["tsi_long"], c["tsi_short"], c["tsi_sig"], c["source"], tf_word(c["tf"])),
        "EMA 1 %d%s" % (c["ema1"], (" · EMA 2 %d" % c["ema2"]) if c["ema2"] else ""),
        "Stop %s · Target %s" % (sl_t(""), tp_t("")),
        "Ignore opposite crossover in a trade: %s" % oo(c["hold"]),
        "Buy in DOWNTREND: %s · stop %s · target %s" % (oo(c["bd_allow"]), sl_t("bd_"), tp_t("bd_")),
        "Sell in UPTREND: %s · stop %s · target %s" % (oo(c["su_allow"]), sl_t("su_"), tp_t("su_")),
        "Flip: buy-in-downtrend %s · sell-in-uptrend %s" % (oo(c["flip_bd"]), oo(c["flip_su"])),
        "Re-entry reverse: %s (stop %s · target %s)" % (oo(c["re_on"]), sl_t("re_"), tp_t("re_")),
        "Re-entry same direction: buy-in-uptrend %s · sell-in-downtrend %s" % (oo(c["re_buy_up"]), oo(c["re_sell_dn"])),
        "Money: budget $%g · leverage %gx · fee %g%%" % (c["budget"], c["lev"], c["fee"]),
        "Skipped trades: late flip / re-entry %s" % ("only if the price is within %g%% of the stop distance" % c["late_pct"] if c["late_mode"] == "near" else "always at market")])


def trades_text(st):
    rows = st["history"][-8:]
    out = ["🧾 LAST TRADES", LINE]
    if not rows:
        out.append("No closed trades yet.")
    for r in rows:
        out.append("%s %s %s→%s · %s pts · %s · %s%s" % ("🟢" if r["side"] == 1 else "🔴", T.ist(r["t_out"], "%d %b %H:%M"), n1(r["entry"]), n1(r["exit"]),
                                                          pts_txt(r["pts"]), usd_txt(r["usd"]), r["why"], " · REAL" if r.get("real") else (" · GHOST (not traded)" if r.get("ghost") else (" · CATCH-UP" if r.get("replay") else ""))))
    out.append(totals_line(st))
    return "\n".join(out)


# ============================ typed codes ============================
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def parse_replay(rest):
    """'5 dec 22:30 buy' / '2026-12-05 22:33 sell' / '05/12 22:30 buy' (time = IST) -> ('replay', epoch of that moment, side, readable) or ('err', msg)."""
    import calendar
    import datetime as dt
    s = " %s " % rest.strip().lower()
    side = None
    m = re.search(r"\b(buy|long|sell|short)\b", s)
    if m:
        side = 1 if m.group(1) in ("buy", "long") else -1
        s = s[:m.start()] + " " + s[m.end():]
    m = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?", s)
    if not m:
        return ("err", "Give the candle time like 22:30 (IST). Example:  replay 5 dec 22:30 buy")
    hh, mi = int(m.group(1)), int(m.group(2))
    if m.group(3) == "pm" and hh < 12:
        hh += 12
    if m.group(3) == "am" and hh == 12:
        hh = 0
    s = s[:m.start()] + " " + s[m.end():]
    now_ist = dt.datetime.utcfromtimestamp(time.time() + 19800)
    y = mo = d = None
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if d is None:
        m = re.search(r"\b(\d{1,2})\s*[/.\-]\s*(\d{1,2})(?:\s*[/.\-]\s*(\d{2,4}))?\b", s)
        if m:
            d, mo = int(m.group(1)), int(m.group(2))
            y = (int(m.group(3)) + (2000 if int(m.group(3)) < 100 else 0)) if m.group(3) else None
    if d is None:
        m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s*([a-z]{3,9})\.?(?:\s+(\d{4}))?\b", s)
        if m and m.group(2)[:3] in MONTHS:
            d, mo = int(m.group(1)), MONTHS[m.group(2)[:3]]
            y = int(m.group(3)) if m.group(3) else None
    if d is None:
        m = re.search(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s+(\d{4}))?\b", s)
        if m and m.group(1)[:3] in MONTHS:
            mo, d = MONTHS[m.group(1)[:3]], int(m.group(2))
            y = int(m.group(3)) if m.group(3) else None
    if d is None:
        return ("err", "Give the date like 5 dec or 05/12/2026. Example:  replay 5 dec 22:30 buy")
    try:
        year = y or now_ist.year
        when = dt.datetime(year, mo, d, hh, mi)
        if y is None and when > now_ist + dt.timedelta(days=1):
            when = dt.datetime(year - 1, mo, d, hh, mi)
    except ValueError:
        return ("err", "That date or time does not exist. Example:  replay 5 dec 22:30 buy")
    ts = calendar.timegm(when.timetuple()) - 19800
    return ("replay", ts, side, "%s %s" % (when.strftime("%d %b %Y %H:%M"), ("BUY" if side == 1 else "SELL") if side else "?"))


def parse(text):
    """One typed line -> ('cmd', name) | ('set', {key: value}, 'readable') | ('err', message) | None."""
    t = (text or "").strip().lower().lstrip("/")
    if not t:
        return None
    mr = re.match(r"^(replay|catchup|catch up|catch-up|catch)\b(.*)$", t)
    if mr:
        return parse_replay(mr.group(2))
    w = norm(t)
    words = {"start": "start", "begin": "start", "run": "start", "stop": "stop", "pause": "stop", "exit": "exit", "close": "exit", "squareoff": "exit",
             "status": "status", "state": "status", "settings": "settings", "setting": "settings", "config": "settings", "trades": "trades", "history": "trades",
             "pnl": "trades", "help": "help", "codes": "help", "code": "help", "list": "help", "commands": "help", "reset": "reset", "defaults": "defaults",
             "default": "defaults", "real": "real", "realtrade": "real", "live": "real", "realmoney": "real", "confirm": "confirm", "yes": "confirm",
             "paper": "paper", "papertrade": "paper", "demo": "paper"}
    if w in words:
        return ("cmd", words[w])
    m = re.fullmatch(r"(\d+)(m|min|h|hr)", w)
    if m and tf_of(w):
        return ("set", {"tf": tf_of(w)}, "5 · Candle size = %s" % tf_word(tf_of(w)))
    m = re.match(r"^\s*(\d{1,3})\s*[.:=)\-]*\s*(.*?)\s*$", t)
    if m:
        num = int(m.group(1))
        row = REG.get(num)
        if not row:
            return ("err", "There is no setting %d. Type help for the list." % num)
        val, err = parse_value(row, m.group(2))
        if err:
            return ("err", err)
        return ("set", {row[1]: val}, "%d · %s = %s" % (num, row[2].split(" (")[0], show_val(val)))
    return None


# ============================ the run ============================
def send_events(st, ev, data, k):
    bars, tsi, sg, e1, e2 = data
    b = bars[k]
    tf = tf_word(st["cfg"]["tf"])
    for name, d in ev:
        if name == "exit":
            (book_ghost if d.get("ghost") else book)(st, d)
            H.card(exit_text(st, d), render(bars, tsi, sg, e1, e2, k, [(d["entry"], "entry", "#e6edf3"), (d["exit"], "exit", "#ffd54f")], "BTCUSD %s · exit" % tf, k))
        elif name == "entry":
            lines = [(d["entry"], "entry", "#e6edf3")]
            if d["sl"] is not None:
                lines.append((d["sl"], "SL", "#ef5350"))
            if d["tp"] is not None:
                lines.append((d["tp"], "TARGET", "#26a69a"))
            H.card(entry_text(st, d, d["why"], b, tsi[k], sg[k], e1[k]), render(bars, tsi, sg, e1, e2, k, lines, "BTCUSD %s · %s" % (tf, d["label"]), k))
        elif name == "pend":
            H.card(pend_text(d), render(bars, tsi, sg, e1, e2, k, [(d["entry"], "re-entry level", "#ffa726")], "BTCUSD %s · waiting" % tf, k))
        elif name == "pend_cancel":
            H.send("🚫 The waiting re-entry order at %s was cancelled." % n1(d["entry"]))


def load_data_since(cfg, ts):
    """Candles from before moment ts (epoch) until now, with the usual warm-up for the indicators."""
    warm = max(500, 4 * cfg["ema1"] + 100) * max(1, cfg["tf"] // 15)
    n15 = int((time.time() - ts) / B15) + warm
    c15 = fetch_15m_long(min(n15, 12000))
    return T.aggregate(c15, cfg["tf"]), c15


def k_at(bars, t):
    """How many finished candles there were at moment t (so bars[k-1] is the last finished candle then)."""
    k = 0
    for b in bars:
        if b["end"] <= t:
            k += 1
        else:
            break
    return k


def live_price(api):
    try:
        res = delta_get("/v2/tickers/%s" % T.SYMBOL, None, 15).get("result", {})
        return float(res.get("mark_price") or res.get("close"))
    except Exception as e:
        print("live price failed:", str(e)[:100], flush=True)
        return None


def build_followup(cfg, cur, bars, pos, rec, t):
    """The trade `pos` was closed by `rec` at moment t. What do your settings say happens next? -> (kind, new trade / waiting order, new cur).
    kind: 'flip' | 're' (reverse re-entry) | 'pend' (same-direction waiting order) | None. Only a stop loss starts anything."""
    if rec["why"] != "SL" or not cfg["running"]:
        return None, None, cur
    px = rec["exit"]
    kb = k_at(bars, t)
    if pos.get("flip"):
        side = 1 if pos["flip"]["long"] else -1
        sl, tp = levels(cfg, "", bars, kb, side, px)
        fl = new_pos(cfg, side, px, sl, tp, "flip", int(t), "FLIP %s (after the stop loss)" % ("BUY" if side == 1 else "SELL"))
        fl["replay"] = pos.get("replay")
        return "flip", fl, {"entry": px, "sl": sl, "tp": tp, "long": side == 1, "is_re": True, "same_on": False, "is_same": cur["is_same"]}
    if cfg["re_on"] and not cur["is_re"]:
        side = -1 if cur["long"] else 1
        sl, tp = levels(cfg, "re_", bars, kb, side, px)
        rp = new_pos(cfg, side, px, sl, tp, "re", int(t), "RE-ENTRY %s (reverse after the stop loss)" % ("BUY" if side == 1 else "SELL"))
        rp["replay"] = pos.get("replay")
        return "re", rp, {"entry": px, "sl": sl, "tp": tp, "long": side == 1, "is_re": True, "same_on": False, "is_same": cur["is_same"]}
    if cur["same_on"] and not cur["is_same"]:
        return "pend", {"long": cur["long"], "entry": cur["entry"], "sl": cur["sl"], "tp": cur["tp"], "t": int(t), "replay": pos.get("replay")}, cur
    return None, None, cur


def touch_process(st, data, cs, lp=None):
    """PAPER mode. cs = finished 1-minute candles in time order (t, o, h, l, c); lp = the live price (the minute that is not finished yet).
    Stop loss / target are booked at the touch, then at once the flip, the reverse re-entry or the waiting same-direction order; a waiting order
    fills when the price comes back. Returns events like step(): ('exit', rec) ('entry', pos+why) ('pend', dict). Booking is done by the caller."""
    cfg = st["cfg"]
    bars = data[0]
    ev = []
    now = int(time.time())
    seq = [(c[0], c[0] + 60, path_of({"o": c[1], "h": c[2], "l": c[3], "c": c[4]})) for c in cs]
    if lp is not None:
        seq.append((None, None, [lp, lp, lp, lp]))
    for t0, t1, P in seq:
        pos, pend = st["pos"], st["pend"]
        live = t0 is None
        if pos:
            if pos.get("ghost") or pos.get("real"):
                return ev
            if t1 is not None and t1 <= pos["t"]:
                continue                                       # this minute ended before the trade existed
            r = check_exit(pos, P, 0.0)
            if not r:
                if t1:
                    pos["watch_t"] = t1
                continue
            px, why = r
            if live:
                px, t1 = (pos["sl"] if why == "SL" else pos["tp"]), now
            rec = make_rec(pos, px, why, t1)
            ev.append(("exit", rec))
            st["pos"] = None
            kind, obj, ncur = build_followup(cfg, st["cur"], bars, pos, rec, t1)
            st["cur"] = ncur
            if kind in ("flip", "re"):
                obj["watch_t"] = t1
                st["pos"] = obj
                ev.append(("entry", dict(obj, why="the stop loss was touched, " + ("flipped at the stop price" if kind == "flip" else "trade in the opposite direction"))))
            elif kind == "pend":
                obj["watch_t"] = t1
                st["pend"] = obj
                ev.append(("pend", dict(obj)))
        elif pend:
            if pend.get("order_id"):
                return ev                                      # a real exchange order: the exchange fills it
            if t1 is not None and t1 <= pend.get("t", 0):
                continue
            f = hit(P, pend["entry"], "ge" if pend["long"] else "le", 0.0)
            if not f:
                if t1:
                    pend["watch_t"] = t1
                continue
            ft = t1 or now
            pos = new_pos(cfg, 1 if pend["long"] else -1, f[1], pend["sl"], pend["tp"], "same", ft, "RE-ENTRY (same direction)")
            pos["replay"] = pend.get("replay")
            pos["watch_t"] = ft
            st["cur"] = {"entry": pend["entry"], "sl": pend["sl"], "tp": pend["tp"], "long": pend["long"], "is_re": True,
                         "same_on": st["cur"]["same_on"], "is_same": True}
            st["pend"], st["pos"] = None, pos
            ev.append(("entry", dict(pos, why="the price came back to the original entry price")))
            r = check_exit(pos, P, f[0]) if not live else None
            if r:
                ev.append(("exit", make_rec(pos, r[0], r[1], ft)))
                st["pos"] = None
        else:
            break
    return ev


def paper_watch(st, data, api, now):
    """Every run in paper mode: did the price touch the stop loss / target of the open paper trade, or the level of the waiting order?"""
    obj = st["pos"] or st["pend"]
    if st["mode"] != "paper" or not TOUCH_PAPER or not obj or obj.get("ghost") or obj.get("real") or obj.get("order_id"):
        return
    t0 = int(obj.get("watch_t") or obj.get("t") or now)
    t0 -= t0 % 60
    try:
        cs = fetch_1m(t0, int(now))
    except Exception as e:
        print("touch candles failed:", str(e)[:100], flush=True)
        return
    ev = touch_process(st, data, cs, live_price(api))
    if ev:
        save_state(st)
        send_events(st, ev, data, len(data[0]) - 1)


def do_replay(st, p):
    """Catch up an older trade: take the signal candle you name, build the trade from it and walk forward with the normal rules. Paper only."""
    cfg = st["cfg"]
    _, ts, side, label = p
    if st["mode"] == "real":
        return ["⛔ A catch-up is paper only. Type paper first. (While a catch-up trade is open, real is refused.)"]
    if not cfg["running"]:
        return ["⛔ Type start first, then send the replay line again."]
    if side is None:
        return ["⚠️ Add buy or sell. Example:  replay 5 dec 22:30 buy"]
    rp = st.get("replay")
    if st["pos"] or st["pend"] or st.get("ghost") or (rp and rp.get("active")):
        return ["⛔ A trade or a waiting order is already open. Type exit first, then the replay line."]
    try:
        bars, c15 = load_data_since(cfg, ts)
        tsi, sg, e1, e2 = indicators(bars, cfg)
    except Exception as e:
        return ["❌ Could not read the candles: %s. Send the line again in a minute." % str(e)[:150]]
    k0 = next((k for k, b in enumerate(bars) if b["t"] <= ts < b["end"]), None)
    if k0 is None or k0 < 2:
        return ["⚠️ No finished %s candle contains %s (candles %s to %s). Check the date and time." % (
            tf_word(cfg["tf"]), T.ist(ts, "%d %b %Y %H:%M"), T.ist(bars[0]["t"], "%d %b %H:%M"), T.ist(bars[-1]["t"], "%d %b %H:%M"))]
    sb = bars[k0]
    notes = []
    if sb["t"] != ts:
        notes.append("ℹ️ The %s candle that contains %s opens at %s. That candle is used as the signal candle." % (
            tf_word(cfg["tf"]), T.ist(ts, "%H:%M"), T.ist(sb["t"], "%d %b %H:%M")))
    nat_buy = tsi[k0] is not None and tsi[k0 - 1] is not None and tsi[k0 - 1] <= sg[k0 - 1] and tsi[k0] > sg[k0]
    nat_sell = tsi[k0] is not None and tsi[k0 - 1] is not None and tsi[k0 - 1] >= sg[k0 - 1] and tsi[k0] < sg[k0]
    if (side == 1 and not nat_buy) or (side == -1 and not nat_sell):
        notes.append("⚠️ The bot's own TSI (%s) does not show a %s crossover on that candle%s. Your instruction is followed anyway. "
                     "If TradingView shows it, check the TSI settings 1 to 3." % (
                         "%d/%d/%d" % (cfg["tsi_long"], cfg["tsi_short"], cfg["tsi_sig"]), "BUY" if side == 1 else "SELL",
                         " (TSI %.2f, signal %.2f)" % (tsi[k0], sg[k0]) if tsi[k0] is not None else ""))
    saved = json.loads(json.dumps({k: st[k] for k in ("pos", "pend", "cur", "ext_exit", "replay")}))
    st["replay"] = {"t": sb["t"], "side": side, "active": True}
    opener = lambda kk: open_price(bars, kk)
    data = (bars, tsi, sg, e1, e2)
    events, _x = step(st, bars, tsi, sg, e1, k0, opener)             # the signal candle: the trade is built from it
    if st["pos"] is None:
        st.update(saved)
        down = e1[k0] is not None and sb["c"] < e1[k0]
        why = ("Buy in DOWNTREND is switched off (setting 24)." if side == 1 and down and not cfg["bd_allow"] else
               "Sell in UPTREND is switched off (setting 32)." if side == -1 and not down and e1[k0] is not None and not cfg["su_allow"] else
               "The settings do not allow this trade.")
        return notes + ["⚠️ No trade was built from that candle. %s" % why]
    events = list(events)
    t_in = st["pos"]["t"]
    try:
        cs_all = fetch_1m(t_in - t_in % 60, int(time.time())) if TOUCH_PAPER else []
    except Exception as e:
        st.update(saved)
        return notes + ["❌ Could not read the 1-minute candles: %s. Send the line again in a minute." % str(e)[:150]]
    ci = 0
    for k in range(k0 + 1, len(bars)):
        mins = []
        while ci < len(cs_all) and cs_all[ci][0] < bars[k]["end"]:
            if cs_all[ci][0] >= bars[k]["t"]:
                mins.append(cs_all[ci])
            ci += 1
        if mins and (st["pos"] or st["pend"]):
            events += touch_process(st, data, mins)                  # stop loss / target / flip / re-entries at the touch
        ev, _x = step(st, bars, tsi, sg, e1, k, opener)              # signals at the candle close
        events += ev
    lines = []
    for name, d in events:
        if name == "entry":
            lines.append("%s ENTRY %s · %s · entry %s · stop %s · target %s" % (
                "🟢" if d["side"] == 1 else "🔴", d["label"], T.ist(d["t"], "%d %b %H:%M"), n1(d["entry"]),
                n1(d["sl"]) if d["sl"] is not None else "none", n1(d["tp"]) if d["tp"] is not None else "none"))
        elif name == "exit":
            d["replay"] = True
            book(st, d)
            lines.append("%s %s · %s · %s → %s · %s pts" % (
                "✅" if d["usd"] > 0 else "❌", {"SL": "STOP LOSS", "TP": "TARGET"}.get(d["why"], d["why"].upper()), T.ist(d["t_out"], "%d %b %H:%M"),
                n1(d["entry"]), n1(d["exit"]), pts_txt(d["pts"])))
        elif name == "pend":
            lines.append("⏳ waiting order (same direction) at %s" % n1(d["entry"]))
        elif name == "pend_cancel":
            lines.append("🚫 waiting order cancelled")
    st["last_end"] = bars[-1]["end"]
    head = ["🔁 CATCH-UP · %s signal candle %s–%s" % ("BUY" if side == 1 else "SELL", T.ist(sb["t"], "%d %b %H:%M"), T.ist(sb["end"], "%H:%M")), LINE]
    if len(lines) > 14:
        lines = lines[:2] + ["… %d more steps …" % (len(lines) - 8)] + lines[-6:]
    now_l = []
    pos = st["pos"]
    if pos:
        move = (bars[-1]["c"] - pos["entry"]) * pos["side"]
        now_l.append("NOW: trade OPEN since %s · from %s · stop %s · target %s · last close %s (%s pts)" % (
            T.ist(pos["t"], "%d %b %H:%M"), n1(pos["entry"]), n1(pos["sl"]) if pos["sl"] is not None else "none",
            n1(pos["tp"]) if pos["tp"] is not None else "none", n1(bars[-1]["c"]), pts_txt(move)))
        now_l.append("It is followed from now on. New signals are ignored until it ends. The unfinished candle is judged at its close.")
    elif st["pend"]:
        now_l.append("NOW: the trade ended. A same-direction re-entry order waits at %s." % n1(st["pend"]["entry"]))
    else:
        now_l.append("NOW: that cycle is already finished. New signals are taken again from the next crossover.")
    return notes + ["\n".join(head + lines + ["", ] + now_l)]


def advance(st, data, api=None):
    bars, tsi, sg, e1, e2 = data
    if st["last_end"] is None:                                       # first time: start from now, never replay old candles
        st["last_end"] = bars[-1]["end"]
        return
    new = [k for k, b in enumerate(bars) if b["end"] > st["last_end"]]
    if len(new) > CATCH_UP_MAX:
        H.send("ℹ️ System 3 was not running for %d candles. The older ones are skipped; it continues with the last %d." % (len(new), CATCH_UP_MAX))
        new = new[-CATCH_UP_MAX:]
    for k in new:
        pos_before = dict(st["pos"]) if st["pos"] else None
        ev, ext = step(st, bars, tsi, sg, e1, k, lambda kk: open_price(bars, kk))
        if st["mode"] == "real" and api is not None:
            for name, d in ev:
                if name == "exit" and pos_before:
                    d["_pos"] = pos_before
            ev = real_events(api, st, ev, bars[k])
        st["last_end"] = bars[k]["end"]
        save_state(st)
        send_events(st, ev, (bars, tsi, sg, e1, e2), k)
        save_state(st)


def touch_alerts(st, c15):
    """Paper mode: the exact booking happens at the candle close (like TradingView). This only tells you early that a level was touched."""
    pos = st["pos"]
    if not pos or pos.get("real") or pos.get("warned"):
        return
    cs = [c for c in c15 if c[0] + B15 > pos["t"]]
    for c in cs:
        P = path_of({"o": c[1], "h": c[2], "l": c[3], "c": c[4]})
        r = check_exit(pos, P, 0.0)
        if r:
            pos["warned"] = True
            H.send("⚠️ %s level %s was touched at %s (15m candle). It is booked at the %s candle close.%s" % (
                "Stop loss" if r[1] == "SL" else "Target", n1(pos["sl"] if r[1] == "SL" else pos["tp"]), T.ist(c[0] + B15, "%H:%M"), tf_word(st["cfg"]["tf"]),
                "" if r[1] == "TP" or not pos.get("flip") else " The flip opens then."))
            return


def wait_for_candle(st):
    cfg = st["cfg"]
    if not cfg["running"] and not st["pos"] and not st["pend"]:
        return
    now = time.time()
    bar = cfg["tf"] * 60
    nxt = (int(now // bar) + 1) * bar
    if 0 < nxt - now <= WAIT_MAX_SEC:
        wait = nxt - now + 0.5
        print("waiting %.0f s for the %s candle close" % (wait, tf_word(cfg["tf"])), flush=True)
        time.sleep(wait)
        t0 = time.time()
        while time.time() - t0 < PROBE_MAX_SEC:
            try:
                bars = T.aggregate(fetch_15m_long(8), cfg["tf"])
                if bars and bars[-1]["end"] >= nxt:
                    return
            except Exception as e:
                print("probe:", str(e)[:100], flush=True)
            time.sleep(1)


def status_card(st, data):
    bars, tsi, sg, e1, e2 = data
    k = len(bars) - 1
    lines = []
    txt = [settings_text(st), LINE]
    pos = st["pos"]
    if pos:
        px = bars[-1]["c"]
        pts = (px - pos["entry"]) * pos["side"]
        txt.append("Open %s: %s %s BTC from %s · now %s · %s pts" % ("REAL trade" if pos.get("real") else ("GHOST trade (skipped, followed in the background)" if pos.get("ghost") else "paper trade"), "BUY" if pos["side"] == 1 else "SELL",
                                                                       pos["qty"], n1(pos["entry"]), n1(px), pts_txt(pts)))
        txt.append("Stop %s · target %s" % (n1(pos["sl"]) if pos["sl"] is not None else "none", n1(pos["tp"]) if pos["tp"] is not None else "none"))
        lines = [(pos["entry"], "entry", "#e6edf3")] + ([(pos["sl"], "SL", "#ef5350")] if pos["sl"] is not None else []) + \
                ([(pos["tp"], "TARGET", "#26a69a")] if pos["tp"] is not None else [])
    else:
        txt.append("No open trade.")
    if st["pend"]:
        txt.append("Waiting re-entry at %s" % n1(st["pend"]["entry"]))
        lines.append((st["pend"]["entry"], "re-entry", "#ffa726"))
    if tsi[k] is not None:
        txt.append("Last candle %s · TSI %.2f / signal %.2f · EMA%d %s" % (T.ist(bars[k]["end"], "%d %b %H:%M"), tsi[k], sg[k], st["cfg"]["ema1"], n1(e1[k])))
    txt.append(totals_line(st))
    text = "\n".join(txt)
    png = render(bars, tsi, sg, e1, e2, k, lines, "BTCUSD %s · status" % tf_word(st["cfg"]["tf"]))
    if len(text) <= 1000:
        H.card(text, png)
    else:
        H.send(text)
        H.send_photo(png)


def real_check_text(st, api):
    cfg = st["cfg"]
    pid, cv, tick = real_ctx(api)
    size, _raw = api.position(pid)
    free, total = api.available(T.WALLET_ASSET)
    price = api.last_price()
    n = max(int(math.floor(cfg["budget"] * cfg["lev"] / price / cv)), 1)
    need = n * price * cv * T.fx() / cfg["lev"]
    return size, free, n, need, price


def cancel_pend_order(api, st):
    p = st.get("pend")
    if p and p.get("order_id") and api is not None:
        try:
            api.cancel(p["order_id"], real_ctx(api)[0])
        except Exception as e:
            print("cancel pend failed:", str(e)[:120], flush=True)
        st["pend"] = None


def apply_commands(st, texts, api, data_fn):
    cfg = st["cfg"]
    notes = []
    want_status = False
    tf_changed = False
    for text in texts:
        p = parse(text)
        if p is None:
            notes.append("❓ '%s' is not a system 3 code. Type help." % text.strip()[:40])
            continue
        if p[0] == "err":
            notes.append("⚠️ " + p[1])
            continue
        if p[0] == "replay":
            notes.extend(do_replay(st, p))
            want_status = True
            continue
        if p[0] == "set":
            old = cfg["tf"]
            cfg.update(p[1])
            if cfg["tf"] != old:
                st["last_end"] = None
                tf_changed = True
            notes.append("✅ " + p[2])
            continue
        name = p[1]
        if name == "start":
            if not cfg["running"]:
                st["last_end"] = None
            cfg["running"] = True
            notes.append("▶️ System 3 is RUNNING (%s). It trades from the next TSI crossover." % ("REAL MONEY" if st["mode"] == "real" else "paper"))
        elif name == "stop":
            cfg["running"] = False
            cancel_pend_order(api, st)
            notes.append("⏸ System 3 STOPPED: no new trades, no re-entries.%s" % (
                " The open trade keeps its stop loss and target. Type exit to close it." if st["pos"] else ""))
        elif name == "exit":
            if st["pos"] and st["pos"].get("ghost"):
                st["pos"], st["ghost"], st["ext_exit"] = None, None, None
                notes.append("👻 The skipped (ghost) trade is dropped. No order was ever placed for it.")
            elif st["pos"]:
                try:
                    bars, c15 = data_fn()
                    pos = st["pos"]
                    px, why = bars[-1]["c"], "manual"
                    if pos.get("real"):
                        px, _w = real_close(api, pos, bars[-1]["c"])
                    else:
                        px = live_price(api) or px
                    rec = make_rec(pos, px, "manual", bars[-1]["end"])
                    book(st, rec)
                    st["pos"], st["pend"], st["ext_exit"] = None, None, None
                    H.send(exit_text(st, rec))
                except Exception as e:
                    notes.append("❌ Could not close: %s" % str(e)[:200])
            elif st["pend"]:
                cancel_pend_order(api, st)
                st["pend"] = None
                notes.append("🚫 The waiting re-entry order was cancelled.")
            else:
                notes.append("ℹ️ No open trade.")
        elif name == "status":
            want_status = True
        elif name == "settings":
            notes.append(settings_text(st))
        elif name == "trades":
            notes.append(trades_text(st))
        elif name == "help":
            notes.extend(help_texts(st))
        elif name == "reset":
            if st["pos"] or st["pend"]:
                notes.append("⛔ Close the trade first (type exit), then reset.")
            else:
                st["totals"] = fresh_totals()
                st["history"] = []
                notes.append("🧹 The totals are cleared.")
        elif name == "defaults":
            run = cfg["running"]
            cfg.clear()
            cfg.update(DEFAULTS)
            cfg["running"] = run
            st["last_end"] = None
            notes.append("♻️ All settings are back to the defaults.")
            notes.append(settings_text(st))
        elif name == "real":
            if st["mode"] == "real":
                notes.append("ℹ️ Already in REAL mode.")
            elif H.PAUSED:
                notes.append("⛔ Real trading is blocked: the GitHub variable BOT_PAUSE is 1 (watch only). Set BOT_PAUSE to 0 in the repo (Settings > Variables), then type real again.")
            elif st["pos"] or st["pend"]:
                notes.append("⛔ Close the paper trade first (type exit), then type real.")
            else:
                try:
                    size, free, n, need, price = real_check_text(st, api)
                    if size != 0:
                        notes.append("⛔ Delta already has an open position (%g contract(s)). Close it first, then type real." % size)
                    else:
                        st["real_ask"] = time.time()
                        warn = "" if free >= need * (1 + T.MARGIN_BUFFER) else "\n⚠️ Free balance is LOWER than the margin needed. A trade would not open."
                        notes.append("\n".join(["💰 REAL MONEY · please confirm", LINE,
                                                "Trades will be placed on your Delta account (%s)." % T.MODE.upper(),
                                                "Size per trade: %d contract(s) = %g BTC (budget $%g × %gx)" % (n, n * 0.001, cfg["budget"], cfg["lev"]),
                                                "Margin needed ≈ %.2f %s · free balance %.2f %s%s" % (need, T.WALLET_ASSET, free, T.WALLET_ASSET, warn),
                                                "Every trade gets an exchange stop loss and target.",
                                                "Everything works as in paper mode. The flip is a stop-and-reverse order on Delta, the same-direction re-entry is a stop order at the old entry price. Their new stop loss / target are placed at the next check (the bot checks every minute).",
                                                "Type  confirm  within %d minutes to go live. Anything else cancels." % (CONFIRM_SEC // 60)]))
                except Exception as e:
                    notes.append("❌ Could not check Delta: %s" % str(e)[:200])
        elif name == "confirm":
            if st["mode"] == "paper" and st["real_ask"] and time.time() - st["real_ask"] <= CONFIRM_SEC and not H.PAUSED:
                st["mode"], st["real_ask"] = "real", 0
                notes.append("💰 REAL MODE is ON. The next TSI signal opens a real trade on Delta (while the system is RUNNING). Type paper to go back.")
                if not cfg["running"]:
                    notes.append("ℹ️ System 3 is STOPPED. Type start when you want it to trade.")
            else:
                notes.append("ℹ️ Nothing to confirm. Type real first.")
        elif name == "paper":
            if st["mode"] == "paper":
                notes.append("ℹ️ Already in paper mode.")
            elif st["pos"] or st["pend"]:
                notes.append("⛔ A real trade is open. Type exit to close it first, then paper.")
            else:
                st["mode"] = "paper"
                notes.append("📝 PAPER MODE is ON. No order goes to Delta.")
        if name not in ("confirm", "real"):
            st["real_ask"] = 0
    if tf_changed:
        notes.append("ℹ️ New candle size: it works from the next %s candle." % tf_word(cfg["tf"]))
    oks = [n for n in notes if n.startswith("✅")]
    bad = [n for n in notes if n.startswith("⚠️") or n.startswith("❓")]
    rest = [n for n in notes if n not in oks and n not in bad]
    if oks:
        H.send("\n".join(oks) + "\nWorks from the next candle.")
    if bad:
        H.send("\n".join(bad))
    for n in rest:
        H.send(n)
    return want_status


def run(items, api=None):
    """items = [(text, source)] typed by you (the system words are already taken out by systems.py)."""
    st = load_state()
    texts = [t for t, s in items]
    cache = {}

    def data_fn():
        if "d" not in cache:
            cache["d"] = load_data(st["cfg"])
        return cache["d"]

    want_status = apply_commands(st, texts, api, data_fn) if texts else False
    ghost_housekeeping(st)
    save_state(st)
    cfg = st["cfg"]
    if not (cfg["running"] or st["pos"] or st["pend"] or want_status):
        return
    if not want_status:
        wait_for_candle(st)
        cache.clear()
    try:
        bars, c15 = data_fn()
        if len(bars) < 60:
            raise RuntimeError("only %d candles received" % len(bars))
        tsi, sg, e1, e2 = indicators(bars, cfg)
        if st["mode"] == "real" and api is not None:
            real_reconcile(api, st, (bars, tsi, sg, e1, e2), c15, time.time())
            ghost_watch(api, st, (bars, tsi, sg, e1, e2), time.time())
        else:
            paper_watch(st, (bars, tsi, sg, e1, e2), api, time.time())
        advance(st, (bars, tsi, sg, e1, e2), api)
        ghost_housekeeping(st)
        if want_status:
            status_card(st, (bars, tsi, sg, e1, e2))
        st["problem_n"] = 0
    except T.Halt as e:
        cfg["running"] = False
        H.send("🛑 SYSTEM 3 HALTED: %s\nCheck Delta, then type start." % str(e)[:250])
    except Exception as e:
        print("problem:", str(e)[:200], flush=True)
        st["problem_n"] += 1                                   # a single failed run is normal (Delta sometimes refuses one request): tell only if it keeps failing
        if st["problem_n"] >= 3 and time.time() - st["problem_at"] > 1800:
            st["problem_at"] = time.time()
            H.send("⚠️ PROBLEM system 3 (%d runs in a row): %s. It will try again on the next run." % (st["problem_n"], str(e)[:150]))
    save_state(st)
