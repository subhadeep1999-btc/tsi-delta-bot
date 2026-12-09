"""
Hilega-Milega bot for Delta Exchange India BTCUSD perpetual (DEMO by default).

Rules
  - RSI(9) of the close on 45m or 1h candles (typed: 45m / 1h). RED (RSI above 50) = BUY, BLUE (RSI 50 or below) = SELL.
  - The signal is taken when a candle CLOSES in the new colour. The run waits for that close and trades within seconds.
  - New colour: close the bot's running trade (profit or loss) and open the opposite one, at market.
  - Every bot trade: stop loss = low (buy) / high (sell) of the candle BEFORE the entry candle (the entry candle = the candle that
    closed in the new colour); target = TARGET_PTS (1000) points from the entry, as a reduce-only limit order on Delta.
  - Size: LOT_BTC (0.004 BTC = 4 contracts) at HG_LEVERAGE (50x).
  - Nothing trades until you type  start.  After  stop  no new trade is opened.
  - Commands are typed in Telegram (capital or small letters) or in the GitHub "Run workflow" box. See CODES below.
  - A position you open by hand on Delta is only watched: type  SL  and/or  TARGET  and the bot adds them.
  - Charts are sent to Telegram with every open, close and on  status.

Runs ONCE per call (cron-job.org calls it every few minutes through GitHub Actions). A run that starts shortly before a
candle close waits for it and trades within seconds.
Secrets (environment): DELTA_API_KEY DELTA_API_SECRET DELTA_PROXY HG_TG_TOKEN HG_TG_CHAT_ID (falls back to TG_TOKEN / TG_CHAT_ID)
"""
import io
import os
import re
import sys
import csv
import json
import math
import time
from datetime import datetime

import requests

import tsi_bot as T

env = T.env
ist = T.ist

# ======================= SETTINGS =======================
LOT_BTC = env("LOT_BTC", 0.004)                  # position size in BTC (0.004 BTC = 4 contracts of 0.001)
LEVERAGE = int(float(env("HG_LEVERAGE", 50)))
TARGET_PTS = env("TARGET_PTS", 1000)             # target distance in points
FALLBACK_SL_PTS = env("FALLBACK_SL_PTS", 600)    # used only if the candle-based stop would be on the wrong side of the entry
WARN_SL_PTS = env("WARN_SL_PTS", 1500)           # only a warning in the message
WAIT_MAX_SEC = env("HG_WAIT_MAX_SEC", 330)          # a run that starts at most this long before a candle close waits for it
MAX_SIGNAL_AGE_SEC = env("MAX_SIGNAL_AGE_SEC", 600)
PAUSED = str(env("BOT_PAUSE", "0")).strip().lower() in ("1", "true", "yes", "on")   # 1 = WATCH ONLY: real account is read, NO orders are ever sent
PENDING_MAX_SEC = 1800                           # typed codes that could not run (Delta unreachable) are kept this long
MARGIN_BUFFER = 0.10
RSI_LEN = 9
LEVEL = 50.0
HG_CMD = env("HG_CMD", "")                       # typed in the GitHub "Run workflow" box
TG_TOKEN = env("HG_TG_TOKEN", "") or T.TG_TOKEN
TG_CHAT_ID = env("HG_TG_CHAT_ID", "") or T.TG_CHAT_ID
STATE_FILE = env("HG_STATE_FILE", "hilega_state.json")
TRADE_LOG = env("HG_TRADE_LOG", "hilega_trades.csv")
B15 = 900
CHART_CANDLES = int(env("CHART_CANDLES", 120))   # candles drawn in every chart image (at least 100)
# ========================================================

F_MKT, F_LMT = 0.05, 0.02                         # Delta taker fee (market, stop) and maker fee (limit target), in percent


def tag():
    return T.MODE.upper() + (" WATCH-ONLY" if PAUSED else "")


CODES = (
    "📋 CODES (capital or small letters)\n"
    "━━━━━━━━━━━━━━━━\n"
    "Control: start · stop · system 1 · system 2\n"
    "Candle: 45m · 1h\n"
    "Trade: SL · TARGET · continue · re-entry · exit\n"
    "Info: status · codes · help"
)

HELP = (
    "📖 HELP\n"
    "━━━━━━━━━━━━━━━━\n"
    "start: system ON (trades from the NEXT colour change)\n"
    "stop: system OFF (an open trade keeps its SL and target)\n"
    "45m / 1h: candle size for the signal\n"
    "SL: stop loss at the low (buy) / high (sell) of the candle before the entry candle\n"
    "TARGET: target %d points from the entry\n"
    "continue: this trade will NOT exit at the target\n"
    "re-entry: after the next target hit, enter once more, same direction, at the exit price\n"
    "exit: close the open trade now\n"
    "status: what is running now, with a chart\n"
    "system 1 / system 2: 1 = TSI bot, 2 = Hilega bot (close any open trade first)\n"
    "BOT_PAUSE (GitHub variable): 1 = watch only, 0 = real trading" % TARGET_PTS
)

LINE = "━━━━━━━━━━━━━━━━"


def num(x, d=1):
    return ("{:,.%df}" % d).format(x)


def tfw(tf):
    return "1h" if tf == 60 else "45m"


def usd(v):
    """+1.23 USD (about Rs +102); falls back to money() style."""
    if T.WALLET_ASSET.upper() == "USD" and T.INR_PER_USD > 0:
        return "%s$%s (≈ %s₹%s)" % ("-" if v < 0 else "+", num(abs(v), 2), "-" if v < 0 else "+", num(abs(v) * T.INR_PER_USD, 0))
    if T.WALLET_ASSET.upper() == "USD":
        return "%s$%s" % ("-" if v < 0 else "+", num(abs(v), 2))
    return money(v)


def card(text, png=None):
    """One message: the chart with the text as its caption (text must be <= 1000 chars), else text then chart."""
    if png and len(text) <= 1000:
        print(text, flush=True)
        send_photo(png, text)
    else:
        send(text)
        send_photo(png)


# ============================ Telegram ============================
def send(text):
    print(text, flush=True)
    try:
        r = requests.post("https://api.telegram.org/bot%s/sendMessage" % TG_TOKEN,
                          data={"chat_id": TG_CHAT_ID, "text": text}, timeout=20)
        if not r.json().get("ok"):
            print("Telegram error:", r.text[:200], flush=True)
    except Exception as e:
        print("Telegram send failed:", e, flush=True)


def send_photo(png, caption=""):
    if not png:
        return
    try:
        r = requests.post("https://api.telegram.org/bot%s/sendPhoto" % TG_TOKEN,
                          data={"chat_id": TG_CHAT_ID, "caption": caption[:1020]}, files={"photo": ("chart.png", png, "image/png")}, timeout=40)
        if not r.json().get("ok"):
            print("Telegram photo error:", r.text[:200], flush=True)
    except Exception as e:
        print("Telegram photo failed:", e, flush=True)


def read_telegram(st):
    texts = []
    try:
        r = requests.get("https://api.telegram.org/bot%s/getUpdates" % TG_TOKEN,
                         params={"offset": st.get("tg_offset", 0), "timeout": 0}, timeout=20).json()
    except Exception as e:
        print("Telegram read failed:", e, flush=True)
        return texts
    if not r.get("ok"):
        print("Telegram read problem:", str(r)[:150], flush=True)
        return texts
    for u in r.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        if str((m.get("chat") or {}).get("id")) == str(TG_CHAT_ID) and m.get("text"):
            texts.append(m["text"])
    return texts


# ============================ command words ============================
def parse_command(text):
    """Returns one of: start stop 45 60 sl target continue reentry exit status codes resume, or None."""
    t = (text or "").strip().lower()
    t = re.sub(r"^/", "", t)
    t = re.sub(r"[\s_\-\.]+", "", t)
    t = re.sub(r"^(set|add|place|put)", "", t)
    if t in ("start", "on", "begin"):
        return "start"
    if t in ("stop", "off", "pause"):
        return "stop"
    if t in ("45m", "45", "45min", "45minute", "45minutes"):
        return 45
    if t in ("1h", "1hr", "1hour", "60", "60m", "60min"):
        return 60
    if t in ("sl", "stoploss", "stoplos", "stop"):
        return "sl"
    if t in ("target", "trgt", "tgt", "tp", "targ", "trgtr", "takeprofit"):
        return "target"
    if t in ("continue", "cont"):
        return "continue"
    if t in ("reentry", "reenter"):
        return "reentry"
    if t in ("exit", "close", "squareoff"):
        return "exit"
    if t in ("status", "state"):
        return "status"
    if t in ("codes", "code", "list", "commands"):
        return "codes"
    if t in ("help", "info", "guide"):
        return "help"
    if t in ("resume",):
        return "resume"
    return None


# ============================ market, RSI, signal ============================
def wilder_rsi(closes, n):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    up = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, len(closes))]
    dn = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, len(closes))]
    ag, al = sum(up[:n]) / n, sum(dn[:n]) / n
    for i in range(n, len(closes)):
        if i > n:
            ag = (ag * (n - 1) + up[i - 1]) / n
            al = (al * (n - 1) + dn[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def wma_series(values, n):
    """Weighted moving average (weights 1..n, newest heaviest) of a list that may start with None."""
    out = [None] * len(values)
    w = n * (n + 1) / 2.0
    for i in range(len(values)):
        win = values[i - n + 1:i + 1] if i >= n - 1 else None
        if win and all(v is not None for v in win):
            out[i] = sum(v * (k + 1) for k, v in enumerate(win)) / w
    return out


def ema_series(values, n):
    out, e, k = [None] * len(values), None, 2.0 / (n + 1)
    for i, v in enumerate(values):
        if v is None:
            continue
        e = v if e is None else e + k * (v - e)
        out[i] = e
    return out


def daily_lines(c15):
    """EMA(3) of the DAILY highs and DAILY lows (daily candle = 05:30 IST to 05:30 IST). Returns (ends, H, L): the value known after each
    closed day. On a 45m/1h chart the line of the LAST CLOSED day is used (a step line that moves at 05:30 IST), like btc_h3.py."""
    D = T.aggregate(c15, 1440)
    ends, vh, vl, eh, el = [], [], [], None, None
    for d in D:
        eh = d["h"] if eh is None else eh + 0.5 * (d["h"] - eh)
        el = d["l"] if el is None else el + 0.5 * (d["l"] - el)
        ends.append(d["end"]); vh.append(eh); vl.append(el)
    return ends, vh, vl


def daily_at(mkt, t):
    """(H, L) of the last daily candle that was closed at time t, or None."""
    from bisect import bisect_right
    ends, vh, vl = mkt["daily"]
    i = bisect_right(ends, t) - 1
    return (vh[i], vl[i]) if i >= 4 else None


def daily_text(mkt, price):
    d = daily_at(mkt, time.time())
    if not d:
        return ""
    pos = "above both" if price > d[0] else "below both" if price < d[1] else "inside"
    return "Daily EMA3: high %s · low %s → %s" % (num(d[0]), num(d[1]), pos)


def load_market(tf):
    c15 = T.fetch_15m(1500)
    bars = T.aggregate(c15, tf)
    if len(bars) < 60:
        raise RuntimeError("too few candles")
    r = wilder_rsi([b["c"] for b in bars], RSI_LEN)
    return {"c15": c15, "bars": bars, "r": r, "tf": tf, "wma": wma_series(r, 21), "ema3": ema_series(r, 3), "daily": daily_lines(c15)}


def colour(v):
    return "RED" if v > LEVEL else "BLUE"


def label(b):
    return ist(b["t"], "%d %b %H:%M")


# ============================ chart image ============================
def render_chart(mkt, lines=None, title="", mark_end=None):
    """PNG bytes: last candles + Hilega RSI panel (red/blue background). lines = [(price, text, colour)]. None if matplotlib is missing."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception as e:
        print("no chart (matplotlib missing):", str(e)[:80], flush=True)
        return None
    try:
        n = min(CHART_CANDLES, len(mkt["bars"]))
        bars, rs = mkt["bars"][-n:], mkt["r"][-n:]
        fig, (a1, a2) = plt.subplots(2, 1, figsize=(13, 8), gridspec_kw={"height_ratios": [3, 1.3]}, sharex=True)
        fig.patch.set_facecolor("#10151c")
        for a in (a1, a2):
            a.set_facecolor("#10151c")
            a.tick_params(colors="#9aa5b1")
            for s in a.spines.values():
                s.set_color("#2a3441")
        lo, hi = min(b["l"] for b in bars), max(b["h"] for b in bars)
        for k, b in enumerate(bars):
            if mark_end and b["end"] == mark_end:
                a1.axvspan(k - 0.5, k + 0.5, color="#ffd54f", alpha=0.18, lw=0)
                a2.axvspan(k - 0.5, k + 0.5, color="#ffd54f", alpha=0.18, lw=0)
            col = "#26a69a" if b["c"] >= b["o"] else "#ef5350"
            a1.plot([k, k], [b["l"], b["h"]], color=col, lw=1)
            a1.add_patch(Rectangle((k - 0.35, min(b["o"], b["c"])), 0.7, max(abs(b["c"] - b["o"]), (hi - lo) * 0.002), color=col))
        for price, text, col in (lines or []):
            a1.axhline(price, color=col, ls="--", lw=1)
            a1.text(n - 0.4, price, " %s %.1f" % (text, price), color=col, va="bottom", ha="right", fontsize=9)
            lo, hi = min(lo, price), max(hi, price)
        dl = [daily_at(mkt, b["t"]) for b in bars] if mkt.get("daily") else []
        if dl and any(dl):                                               # EMA(3) of the daily high and low, as step lines
            xs = [k for k, d in enumerate(dl) if d]
            hh, ll = [dl[k][0] for k in xs], [dl[k][1] for k in xs]
            a1.step(xs, hh, where="mid", color="#ff8a80", lw=1.4, label="EMA3 daily HIGH %.1f" % hh[-1])
            a1.step(xs, ll, where="mid", color="#b388ff", lw=1.4, label="EMA3 daily LOW %.1f" % ll[-1])
            lo, hi = min(lo, min(ll)), max(hi, max(hh))
            a1.legend(loc="upper left", fontsize=8, facecolor="#10151c", edgecolor="#2a3441", labelcolor="#e6edf3")
        pad = (hi - lo) * 0.06
        a1.set_ylim(lo - pad, hi + pad)
        a1.set_xlim(-1, n)
        a1.set_title(title, color="#e6edf3", fontsize=11)
        a1.grid(color="#1c2530", lw=0.5)
        # Hilega-Milega panel like TradingView: fill between the RSI and the 50 line (pink above, aqua below),
        # white = RSI(9), red = WMA(21) of the RSI, green = EMA(3) of the RSI
        xs2 = [k for k, v in enumerate(rs) if v is not None]
        ys2 = [rs[k] for k in xs2]
        a2.fill_between(xs2, LEVEL, ys2, where=[y >= LEVEL for y in ys2], interpolate=True, color="#e57373", alpha=0.55, lw=0)
        a2.fill_between(xs2, LEVEL, ys2, where=[y < LEVEL for y in ys2], interpolate=True, color="#26c6da", alpha=0.55, lw=0)
        ws, es = (mkt.get("wma") or [])[-n:], (mkt.get("ema3") or [])[-n:]
        if ws:
            a2.plot([k for k, v in enumerate(ws) if v is not None], [v for v in ws if v is not None], color="#ff5252", lw=1.2, label="WMA21")
        if es:
            a2.plot([k for k, v in enumerate(es) if v is not None], [v for v in es if v is not None], color="#66bb6a", lw=1.2, label="EMA3")
        a2.plot(xs2, ys2, color="#ffffff", lw=1.4, label="RSI%d" % RSI_LEN)
        a2.axhline(LEVEL, color="#9aa5b1", lw=0.8)
        allv = ys2 + [v for v in ws if v is not None] + [v for v in es if v is not None] + [LEVEL]
        a2.set_ylim(max(0, min(allv) - 4), min(100, max(allv) + 4))
        a2.legend(loc="upper left", fontsize=8, ncol=3, facecolor="#10151c", edgecolor="#2a3441", labelcolor="#e6edf3")
        a2.set_ylabel("Hilega-Milega", color="#9aa5b1")
        ticks = list(range(0, n, 10))
        a2.set_xticks(ticks)
        a2.set_xticklabels([ist(bars[k]["t"], "%d %H:%M") for k in ticks], rotation=0, fontsize=8)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=100, bbox_inches="tight", facecolor=fig.get_facecolor())
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        print("chart problem:", str(e)[:150], flush=True)
        return None


def trade_lines(trade):
    out = []
    if trade:
        out.append((trade["entry"], "entry", "#e6edf3"))
        if trade.get("sl"):
            out.append((trade["sl"], "SL", "#ff7043"))
        if trade.get("tp"):
            out.append((trade["tp"], "target", "#66bb6a"))
    return out


# ============================ state & logs ============================
def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("running", False)
    st.setdefault("tf", 45)
    st.setdefault("trade", None)
    st.setdefault("manual", None)
    st.setdefault("reentry", False)
    st.setdefault("handled", [])
    st.setdefault("halted", False)
    st.setdefault("codes_date", "")
    st.setdefault("totals", {"closed": 0, "wins": 0, "pts": 0.0, "wallet": 0.0, "days": {}})
    st.setdefault("warned", [])
    st.setdefault("pending", [])
    st.setdefault("ptotals", {"closed": 0, "wins": 0, "pts": 0.0, "wallet": 0.0, "days": {}})
    return st


def save_state(st):
    st["handled"] = st["handled"][-60:]
    st["warned"] = st["warned"][-30:]
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=1)


def log_row(row):
    new = not os.path.exists(TRADE_LOG)
    with open(TRADE_LOG, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_ist", "mode", "event", "side", "entry", "exit", "contracts", "pts", "wallet_pnl", "note"])
        w.writerow(row)


def money(w):
    if T.WALLET_ASSET.upper() == "USD" and T.INR_PER_USD > 0:
        return "%+.4f USD (about Rs %+.0f)" % (w, w * T.INR_PER_USD)
    if T.WALLET_ASSET.upper() == "INR":
        return "Rs %+.0f" % w
    return "%+.4f %s" % (w, T.WALLET_ASSET)


def side_word(s):
    return "BUY (long)" if s == 1 else "SELL (short)"


def fee_pts(entry, exit_px, why):
    """Estimated Delta fees in points: entry at market, exit at market/stop (0.05%) or the limit target (0.02%)."""
    return entry * F_MKT / 100.0 + exit_px * (F_LMT if str(why).upper().startswith("TARGET") else F_MKT) / 100.0


def book_close(st, trade, exit_px, why, now):
    pts = trade["side"] * (exit_px - trade["entry"])
    wallet = pts * trade["cv"] * trade["n"] * T.fx()
    t = st["ptotals"] if trade.get("paper") else st["totals"]
    t["closed"] += 1
    t["wins"] += 1 if pts > 0 else 0
    t["pts"] += pts
    t["wallet"] += wallet
    day = ist(now, "%Y-%m-%d")
    t["days"][day] = t["days"].get(day, 0.0) + wallet
    st["trade"] = None
    log_row([ist(now, "%Y-%m-%d %H:%M"), T.MODE + (" PAPER" if trade.get("paper") else ""), "CLOSE " + why, "BUY" if trade["side"] == 1 else "SELL",
             trade["entry"], exit_px, trade["n"], round(pts, 1), round(wallet, 6), ""])
    return pts, wallet


def totals_text(st, paper=None):
    paper = PAUSED if paper is None else paper
    t = st["ptotals"] if paper else st["totals"]
    today = ist(time.time(), "%Y-%m-%d")
    wr = "%.0f%% wins" % (100.0 * t["wins"] / t["closed"]) if t["closed"] else "no trades yet"
    return "Today: %s\n%s: %s pts (%d trades, %s)" % (usd(t["days"].get(today, 0.0)), "All paper" if paper else "All trades", num(t["pts"], 0), t["closed"], wr)


def held_text(trade, now):
    s_ = max(0, int(now - trade.get("opened_ts", now)))
    h, m = s_ // 3600, (s_ % 3600) // 60
    return ("%dh %dm" % (h, m)) if h else ("%dm" % m)


def close_text(trade, exit_px, why, pts, wallet, now):
    fee = fee_pts(trade["entry"], exit_px, why)
    net = (pts - fee) * trade["cv"] * trade["n"] * T.fx()
    w = str(why).upper()
    title = "STOP LOSS HIT" if w.startswith("STOP") else "TARGET HIT" if w.startswith("TARGET") else "CLOSED (%s)" % str(why).split(" (")[0]
    est = "  (price estimated)" if "estimated" in str(why) else ""
    return ("%s %s%s\n%s\n%s %s → %s · held %s%s\n\nResult: %s pts · %s\nAfter fees: %s" % (
        "✅" if pts > 0 else "❌", title, " · PAPER" if trade.get("paper") else "", LINE,
        "BUY" if trade["side"] == 1 else "SELL", num(trade["entry"]), num(exit_px), held_text(trade, now), est,
        ("%+.0f" % pts), usd(wallet), usd(net)))


def entry_card(head_icon, side, tf, bar, r_now, r_prev, price, trade, lines, paper, mkt, st, closed_text=None, extra=None):
    """Entry message. lines = extra warning lines."""
    d = abs(trade["entry"] - trade["sl"]) if trade.get("sl") else 0
    out = []
    if closed_text:
        out.append(closed_text)
        out.append("")
    out.append("%s %s · %s · %s–%s%s" % (head_icon, "BUY" if side == 1 else "SELL", tfw(tf), ist(bar["t"], "%H:%M"), ist(bar["end"], "%H:%M"), " · PAPER" if paper else ""))
    out.append(LINE)
    out.append("RSI %.1f (was %.1f) → %s · close %s" % (r_now, r_prev, colour(r_now), num(price)))
    out.append("")
    out.append("Entry: %s · %d contracts (%s BTC)" % (num(trade["entry"]), trade["n"], num(trade["n"] * trade["cv"], 3)))
    out.append("Stop: %s (%s pts)" % (num(trade["sl"]), num(d, 0)) if trade.get("sl") else "Stop: not set")
    out.append("Target: %s (%s pts)" % (num(trade["tp"]), num(TARGET_PTS, 0)) if trade.get("tp") else "Target: not set")
    out += lines
    dt = daily_text(mkt, price)
    if dt:
        out.append("")
        out.append(dt)
    out.append("")
    out.append(totals_text(st, paper))
    return "\n".join(out)


# ============================ Delta calls ============================
class HDelta(T.Delta):
    # BOT_PAUSE = 1: nothing that changes the account may be sent, whatever the rest of the code does
    def order(self, *a, **k):
        if PAUSED:
            raise RuntimeError("BOT_PAUSE is 1: watch only, no order sent")
        return super().order(*a, **k)

    def stop_order(self, *a, **k):
        if PAUSED:
            raise RuntimeError("BOT_PAUSE is 1: watch only, no order sent")
        return super().stop_order(*a, **k)

    def cancel(self, *a, **k):
        if PAUSED:
            raise RuntimeError("BOT_PAUSE is 1: watch only, nothing cancelled")
        return super().cancel(*a, **k)

    def set_leverage(self, *a, **k):
        if PAUSED:
            raise RuntimeError("BOT_PAUSE is 1: watch only, leverage not changed")
        return super().set_leverage(*a, **k)

    def target_order(self, side, size, price):
        """Reduce-only limit order = the take-profit."""
        if PAUSED:
            raise RuntimeError("BOT_PAUSE is 1: watch only, no order sent")
        payload = {"product_symbol": T.SYMBOL, "size": int(size), "side": side, "order_type": "limit_order",
                   "limit_price": "%.1f" % price, "reduce_only": True, "time_in_force": "gtc",
                   "client_order_id": "g%d" % int(time.time() * 1000)}
        return self.request("POST", "/v2/orders", payload=payload)


def build_api():
    if T.MODE not in ("demo", "live"):
        raise SystemExit('MODE must be "demo" or "live" (got %r).' % T.MODE)
    if T.MODE == "live" and T.LIVE_CONFIRM != T.LIVE_PHRASE:
        raise SystemExit("Live mode uses REAL MONEY. Set LIVE_CONFIRM to exactly: %s" % T.LIVE_PHRASE)
    key, secret, proxy = T.API_KEY, T.API_SECRET, T.PROXY_URL
    if T.MODE == "demo":
        # the demo (test) exchange has its own account and keys; the fixed-IP proxy is for the live exchange only
        key = env("DELTA_DEMO_API_KEY", "") or key
        secret = env("DELTA_DEMO_API_SECRET", "") or secret
        proxy = T.PROXY_URL if str(env("DEMO_USE_PROXY", "0")).lower() in ("1", "true", "yes") else ""
    if "PASTE_" in key or "PASTE_" in secret:
        raise SystemExit("Set DELTA_API_KEY and DELTA_API_SECRET (for demo: DELTA_DEMO_API_KEY and DELTA_DEMO_API_SECRET).")
    return HDelta(T.LIVE_BASE if T.MODE == "live" else T.DEMO_BASE, key, secret, proxy)


def contracts_for(cv):
    n = int(round(LOT_BTC / cv))
    return max(n, 1)


def cancel_orders(api, pid, trade):
    for name in ("sl_id", "tp_id"):
        oid = (trade or {}).get(name)
        if oid:
            try:
                api.cancel(oid, pid)
            except Exception as e:
                print("cancel %s failed: %s" % (name, str(e)[:120]), flush=True)
            trade[name] = None


def stop_level(side, entry, prev_bar, own_bar=None):
    """Stop = low (buy) / high (sell) of the candle before the entry candle. Returns (price, note)."""
    cand = []
    if prev_bar:
        cand.append((prev_bar["l"] if side == 1 else prev_bar["h"], "candle %s" % label(prev_bar)))
    if own_bar:
        cand.append((own_bar["l"] if side == 1 else own_bar["h"], "entry candle %s (previous candle was on the wrong side)" % label(own_bar)))
    for px, note in cand:
        if (side == 1 and px < entry) or (side == -1 and px > entry):
            return px, note
    return entry - side * FALLBACK_SL_PTS, "fixed %d points (candle levels were on the wrong side)" % FALLBACK_SL_PTS


def place_sl(api, pid, trade, tick, px, note=""):
    close_side = "sell" if trade["side"] == 1 else "buy"
    px = T.round_tick(px, tick)
    r = api.stop_order(close_side, trade["n"], px)
    trade["sl_id"] = (r.get("result", {}) or {}).get("id")
    trade["sl"] = px
    d = abs(trade["entry"] - px)
    txt = "🛡 Stop loss %.1f (%.0f points from entry; %s)" % (px, d, note)
    liq = trade["entry"] * 0.8 / LEVERAGE                       # rough distance at which a %dx position is close to liquidation
    if d > WARN_SL_PTS:
        txt += "\n⚠️ That stop is far (%.0f points)." % d
    if d > liq:
        txt += "\n⚠️ At %dx the position can be liquidated at roughly %.0f points against you, BEFORE this stop. Think about exiting early." % (LEVERAGE, liq)
    return txt


def place_target(api, pid, trade, tick):
    close_side = "sell" if trade["side"] == 1 else "buy"
    px = T.round_tick(trade["entry"] + trade["side"] * TARGET_PTS, tick)
    r = api.target_order(close_side, trade["n"], px)
    trade["tp_id"] = (r.get("result", {}) or {}).get("id")
    trade["tp"] = px
    trade["cont"] = False
    return "🎯 Target %.1f (%d points from entry)" % (px, TARGET_PTS)


def open_trade(api, pid, cv, tick, side, price, now, prev_bar, own_bar, why, sl_override=None):
    if PAUSED:
        raise RuntimeError("BOT_PAUSE is 1: watch only, no order sent")
    lines = []
    n = contracts_for(cv)
    free, total = api.available(T.WALLET_ASSET)
    unit = price * cv * T.fx()
    need = n * unit / LEVERAGE
    if free < need * (1 + MARGIN_BUFFER):
        return None, ["⚠️ NOT OPENED: free balance %.4f %s is below the margin needed (about %.4f). No order placed." % (free, T.WALLET_ASSET, need)]
    api.set_leverage(pid, LEVERAGE)
    got = api.get_leverage(pid)
    if abs(got - LEVERAGE) > 1e-9:
        raise T.ApiError("Leverage is %gx, expected %dx. No order placed." % (got, LEVERAGE))
    resp = api.order("buy" if side == 1 else "sell", n)
    size = T.wait_position(api, pid, lambda s: s != 0)
    if size == 0:
        raise T.Halt("Order sent but no position appeared. Check the Delta account, then type resume.")
    if abs(size) > n or (size > 0) != (side == 1):
        raise T.Halt("Unexpected position %g after ordering %d. Check the account, then type resume." % (size, n))
    _, raw = api.position(pid)
    entry = float(raw.get("entry_price") or T.fill_price(resp, price))
    trade = {"side": side, "entry": entry, "n": int(abs(size)), "cv": cv, "opened_ts": now, "src": "bot",
             "opened_label": ist(now, "%d %b %H:%M IST"), "sl": None, "sl_id": None, "tp": None, "tp_id": None, "cont": False}
    lines.append("📌 OPENED %s %d contract(s) = %.3f BTC at %.1f | %dx | margin about %.4f %s" % (
        side_word(side), trade["n"], trade["n"] * cv, entry, LEVERAGE, trade["n"] * unit / LEVERAGE, T.WALLET_ASSET))
    try:
        if sl_override is not None and ((side == 1 and sl_override < entry) or (side == -1 and sl_override > entry)):
            px, note = sl_override, "same level as the previous trade"
        else:
            px, note = stop_level(side, entry, prev_bar, own_bar)
        lines.append(place_sl(api, pid, trade, tick, px, note))
    except Exception as e:
        lines.append("⚠️ Stop loss NOT placed (%s). Type SL to try again." % str(e)[:150])
    try:
        lines.append(place_target(api, pid, trade, tick))
    except Exception as e:
        lines.append("⚠️ Target NOT placed (%s). Type TARGET to try again." % str(e)[:150])
    log_row([ist(now, "%Y-%m-%d %H:%M"), T.MODE, "OPEN", "BUY" if side == 1 else "SELL", entry, "", trade["n"], "", "", why])
    return trade, lines


def close_market(api, pid, size, hint):
    return T.close_position(api, pid, size, hint)


# ============================ reconcile with Delta ============================
def order_done(api, oid):
    if not oid:
        return None
    try:
        info = api.order_info(oid)
    except Exception:
        return None
    if str(info.get("state", "")).lower() in ("closed", "filled") and info.get("average_fill_price"):
        return float(info["average_fill_price"])
    return None


def reconcile(api, pid, cv, tick, st, mkt, now):
    """The real position on Delta wins. Books closed trades, notices trades you placed by hand. Returns the signed size."""
    size, raw = api.position(pid)
    trade = st["trade"]
    if trade and trade.get("paper"):
        if not PAUSED:
            st["trade"] = None
            send("ℹ️ BOT_PAUSE is now 0, so real trading is ON. The paper trade (%s from %.1f) was dropped. The next colour change opens a REAL trade." %
                 (side_word(trade["side"]), trade["entry"]))
            trade = None
        else:
            paper_check_hits(api, cv, tick, st, mkt, now)
            trade = st["trade"]
            if trade:
                return size
    if trade and size == 0:
        exit_px, why = order_done(api, trade.get("tp_id")), "TARGET hit"
        if exit_px is None:
            exit_px, why = order_done(api, trade.get("sl_id")), "STOP LOSS hit"
        if exit_px is None:
            since = [c for c in mkt["c15"] if c[0] >= trade["opened_ts"] - trade["opened_ts"] % B15]
            hit_sl = trade.get("sl") and bool(since) and ((trade["side"] == 1 and min(c[3] for c in since) <= trade["sl"]) or
                                                          (trade["side"] == -1 and max(c[2] for c in since) >= trade["sl"]))
            hit_tp = trade.get("tp") and bool(since) and ((trade["side"] == 1 and max(c[2] for c in since) >= trade["tp"]) or
                                                          (trade["side"] == -1 and min(c[3] for c in since) <= trade["tp"]))
            if hit_sl and not hit_tp:
                exit_px, why = trade["sl"], "STOP LOSS hit (price estimated at the stop level)"
            elif hit_tp and not hit_sl:
                exit_px, why = trade["tp"], "TARGET hit (price estimated at the target level)"
            else:
                exit_px, why = mkt["c15"][-1][4], "closed outside the bot (price estimated)"
        cancel_orders(api, pid, trade)
        pts, wallet = book_close(st, trade, exit_px, why, now)
        card(close_text(trade, exit_px, why, pts, wallet, now) + "\n" + totals_text(st, False),
             render_chart(mkt, [(trade["entry"], "entry", "#e6edf3"), (exit_px, "exit", "#ffd54f")], "%s closed - %s" % (side_word(trade["side"]), why)))
        if why.startswith("TARGET") and st.get("reentry") and st["running"] and not st["halted"] and not PAUSED:
            st["reentry"] = False
            try:
                last_px = api.last_price()
                new, lines = open_trade(api, pid, cv, tick, trade["side"], last_px, now, None, None, "re-entry after target",
                                        sl_override=trade.get("sl"))
                if new:
                    st["trade"] = new
                warn = [y for x in lines for y in x.split("\n") if y.startswith("⚠️")]
                if new:
                    card("🔁 RE-ENTRY\n%s\n%s again at %s (target exit was %s)\nStop: %s · Target: %s%s" % (
                        LINE, "BUY" if new["side"] == 1 else "SELL", num(new["entry"]), num(exit_px),
                        num(new["sl"]) if new.get("sl") else "not set", num(new["tp"]) if new.get("tp") else "not set",
                        ("\n" + "\n".join(warn)) if warn else ""),
                        render_chart(mkt, trade_lines(new), "Re-entry %s" % side_word(new["side"])))
                else:
                    send("🔁 RE-ENTRY · not opened\n%s\n%s" % (LINE, "\n".join(lines)))
            except T.Halt:
                raise
            except Exception as e:
                send("❌ Re-entry failed: %s" % str(e)[:200])
        return 0
    if trade and ((size > 0) != (trade["side"] == 1) or int(abs(size)) != int(trade["n"])) and size != 0:
        for _ in range(2):                                    # read twice more so one bad answer cannot fool the bot
            time.sleep(2)
            s2, raw = api.position(pid)
            if s2 != size:
                raise T.Halt("Delta's position keeps changing (%g, then %g). Check the account, then type resume." % (size, s2))
        cancel_orders(api, pid, trade)
        st["trade"] = None
        send("ℹ️ [%s] You changed the bot's trade by hand (Delta now shows %g contract(s)). The bot's stop/target orders were cancelled; "
             "it is now a manual trade. Type SL and/or TARGET to protect it." % (tag(), size))
        trade = None
    if not trade and size != 0:
        m = st.get("manual")
        if not m or m.get("size") != size:
            if m is None:
                for _ in range(2):
                    time.sleep(2)
                    s2, raw = api.position(pid)
                    if s2 != size:
                        raise T.Halt("Delta's position keeps changing (%g, then %g). Check the account, then type resume." % (size, s2))
            entry = float(raw.get("entry_price") or mkt["c15"][-1][4])
            st["manual"] = {"size": size, "side": 1 if size > 0 else -1, "entry": entry, "noticed_ts": now,
                            "noticed_label": ist(now, "%d %b %H:%M IST")}
            send("👀 [%s] I see a trade you placed by hand: %s %g contract(s) at %.1f.\nI only watch it. Type SL to add the stop loss "
                 "(low/high of the candle before the entry candle) and TARGET to add a %d-point target. Type exit to close it." %
                 (tag(), side_word(1 if size > 0 else -1), abs(size), entry, TARGET_PTS))
    if size == 0 and st.get("manual"):
        m = st["manual"]
        st["manual"] = None
        send("ℹ️ Your manual trade (%s from %.1f) is closed now. Delta is flat." % (side_word(m["side"]), m["entry"]))
    return size


# ============================ paper trades (BOT_PAUSE = 1) ============================
def paper_open(api, cv, tick, st, side, price, now, prev_bar, own_bar, why, since, sl_override=None):
    """A trade that exists only in the bot's memory. Same size, stop and target as a real one. No order is sent."""
    n = contracts_for(cv)
    if sl_override is not None and ((side == 1 and sl_override < price) or (side == -1 and sl_override > price)):
        px, note = sl_override, "same level as the previous trade"
    else:
        px, note = stop_level(side, price, prev_bar, own_bar)
    sl = T.round_tick(px, tick)
    tp = T.round_tick(price + side * TARGET_PTS, tick)
    trade = {"side": side, "entry": price, "n": n, "cv": cv, "opened_ts": now, "since": since, "src": "paper", "paper": True,
             "opened_label": ist(now, "%d %b %H:%M IST"), "sl": sl, "sl_id": None, "tp": tp, "tp_id": None, "cont": False}
    st["trade"] = trade
    d = abs(price - sl)
    lines = []
    try:
        free, _ = api.available(T.WALLET_ASSET)
        need = n * price * cv * T.fx() / LEVERAGE
        ok = free >= need * (1 + MARGIN_BUFFER)
        lines.append("Margin: %s needed · you have %s %s" % (usd(need).lstrip("+"), usd(free).lstrip("+"), "✓" if ok else "✗ a real trade would be SKIPPED"))
    except Exception as e:
        lines.append("Margin: could not read your balance (%s)" % str(e)[:60])
    liq = price * 0.8 / LEVERAGE
    if d > WARN_SL_PTS:
        lines.append("⚠️ Stop is far: %s pts" % num(d, 0))
    if d > liq:
        lines.append("⚠️ At %dx you can be liquidated about %s pts against you, before this stop" % (LEVERAGE, num(liq, 0)))
    log_row([ist(now, "%Y-%m-%d %H:%M"), T.MODE + " PAPER", "OPEN", "BUY" if side == 1 else "SELL", price, "", n, "", "", why])
    return trade, lines


def paper_close(st, mkt, trade, exit_px, why, when):
    pts, wallet = book_close(st, trade, exit_px, why, when)
    card(close_text(trade, exit_px, why, pts, wallet, when) + "\n" + totals_text(st, True),
         render_chart(mkt, [(trade["entry"], "entry", "#e6edf3"), (exit_px, "exit", "#ffd54f")], "PAPER %s closed - %s" % (side_word(trade["side"]), why)))
    return pts


def paper_check_hits(api, cv, tick, st, mkt, now):
    """Walk the closed 15m candles since the paper trade began. Stop is checked first when one candle touches both."""
    trade = st["trade"]
    if not trade or not trade.get("paper"):
        return
    for c in sorted(mkt["c15"]):
        trade = st["trade"]
        if not trade:
            break
        if c[0] < trade.get("since", trade["opened_ts"]):
            continue
        o, h, l = c[1], c[2], c[3]
        long_ = trade["side"] == 1
        sl, tp = trade.get("sl"), trade.get("tp")
        hit_sl = sl is not None and ((long_ and l <= sl) or (not long_ and h >= sl))
        hit_tp = tp is not None and ((long_ and h >= tp) or (not long_ and l <= tp))
        when = c[0] + B15
        if hit_sl:
            px = min(sl, o) if long_ else max(sl, o)
            paper_close(st, mkt, trade, px, "STOP LOSS hit", when)
            save_state(st)
        elif hit_tp:
            paper_close(st, mkt, trade, tp, "TARGET hit", when)
            if st.get("reentry") and st["running"] and not st["halted"]:
                st["reentry"] = False
                new, lines = paper_open(api, cv, tick, st, trade["side"], tp, when, None, None, "re-entry after target", c[0] + B15, sl_override=sl)
                card("🔁 RE-ENTRY · PAPER\n%s\n%s again at %s (the exit price)\nStop: %s · Target: %s\n%s" % (
                    LINE, "BUY" if new["side"] == 1 else "SELL", num(tp), num(new["sl"]), num(new["tp"]), "\n".join(lines)),
                    render_chart(mkt, trade_lines(new), "PAPER re-entry %s" % side_word(new["side"])))
            save_state(st)


def signal_head_parts(r, i, st, bars):
    return ("🟢" if r[i] > LEVEL else "🔴"), r[i], r[i - 1]


def paper_signal(api, cv, tick, st, mkt, i, side, head, now):
    bars, r = mkt["bars"], mkt["r"]
    closed = None
    trade = st["trade"]
    if trade and trade.get("paper"):
        if trade["side"] == side:
            send("ℹ️ SIGNAL · already %s (paper)\n%s\nNo change." % ("BUY" if side == 1 else "SELL", LINE))
            return
        pts, wallet = book_close(st, trade, bars[i]["c"], "colour change", now)
        closed = close_text(trade, bars[i]["c"], "colour change", pts, wallet, now)
    new, more = paper_open(api, cv, tick, st, side, bars[i]["c"], now, bars[i - 1], bars[i], "%s colour" % colour(r[i]), bars[i]["end"])
    save_state(st)
    card(entry_card("🟢" if side == 1 else "🔴", side, st["tf"], bars[i], r[i], r[i - 1], bars[i]["c"], new, more, True, mkt, st, closed),
         render_chart(mkt, trade_lines(new), "PAPER %s - entry %.1f" % (side_word(side), new["entry"])))


def paper_command(cmd, src, api, cv, tick, st, mkt, now, tr):
    where = "" if src == "telegram" else " (typed in GitHub)"
    if cmd == "sl":
        idx = None
        for k, b in enumerate(mkt["bars"]):
            if b["end"] <= tr["opened_ts"] + 1:
                idx = k
        prev = mkt["bars"][idx - 1] if idx and idx >= 1 else None
        px, note = stop_level(tr["side"], tr["entry"], prev, mkt["bars"][idx] if idx is not None else None)
        tr["sl"] = T.round_tick(px, tick)
        send("✅ PAPER SL%s: stop loss %.1f (%.0f points from entry; %s)" % (where, tr["sl"], abs(tr["entry"] - tr["sl"]), note))
    elif cmd == "target":
        tr["tp"], tr["cont"] = T.round_tick(tr["entry"] + tr["side"] * TARGET_PTS, tick), False
        send("✅ PAPER TARGET%s: %.1f (%d points from entry)" % (where, tr["tp"], TARGET_PTS))
    elif cmd == "continue":
        tr["tp"], tr["cont"] = None, True
        send("➡️ PAPER CONTINUE%s: this paper trade will not exit at the target. It ends at the stop loss, the next colour change, or when you type exit." % where)
    elif cmd == "exit":
        px = api.last_price()
        st["reentry"] = False
        paper_close(st, mkt, tr, px, "exit typed" + where, now)


# ============================ commands ============================
def current_trade_view(st):
    """The open trade the commands work on: the bot's trade, or a manual one turned into a trade record when needed."""
    if st["trade"]:
        return st["trade"], False
    m = st.get("manual")
    if m:
        return {"side": m["side"], "entry": m["entry"], "n": int(abs(m["size"])), "cv": 0.001, "opened_ts": m["noticed_ts"], "src": "manual",
                "opened_label": m["noticed_label"] + " (by hand)", "sl": None, "sl_id": None, "tp": None, "tp_id": None, "cont": False}, True
    return None, False


def status_text(st, api, pid, size):
    trade, manual = current_trade_view(st)
    out = ["📊 STATUS · SYSTEM 2 · %s" % tfw(st["tf"]), LINE,
           "System: %s%s · %s" % ("RUNNING" if st["running"] else "STOPPED", " · HALTED (type resume)" if st["halted"] else "", tag())]
    if trade:
        out.append("Position: %s %d contracts from %s%s" % ("BUY" if trade["side"] == 1 else "SELL", trade["n"], num(trade["entry"]),
                                                          " (your trade)" if manual else " (PAPER)" if trade.get("paper") else ""))
        out.append("Stop: %s · Target: %s%s" % (num(trade["sl"]) if trade.get("sl") else "none", num(trade["tp"]) if trade.get("tp") else "none",
                                                " · CONTINUE on" if trade.get("cont") else ""))
    else:
        out.append("Position: flat")
    out.append("Re-entry: %s" % ("armed" if st.get("reentry") else "off"))
    out.append("")
    out.append(totals_text(st))
    return "\n".join(out)


def apply_command(cmd, src, api, pid, cv, tick, st, mkt, now):
    where = "" if src == "telegram" else " (typed in GitHub)"
    if cmd == "codes":
        send(CODES)
        return
    if cmd == "help":
        send(HELP)
        return
    if cmd == "status":
        size, _ = api.position(pid)
        i = len(mkt["bars"]) - 1
        tr, _ = current_trade_view(st)
        card(status_text(st, api, pid, size) + "\n\nLast closed %s: RSI %.1f = %s\n%s" % (
            ist(mkt["bars"][i]["t"], "%H:%M"), mkt["r"][i], colour(mkt["r"][i]), daily_text(mkt, mkt["bars"][i]["c"])),
             render_chart(mkt, trade_lines(tr), "BTCUSD %s - %s" % (tfw(st["tf"]), "RUNNING" if st["running"] else "STOPPED")))
        return
    if cmd == "resume":
        st["halted"] = False
        send("▶️ Safety halt cleared%s. Check your Delta position first." % where)
        return
    if cmd == "start":
        i = len(mkt["bars"]) - 1
        if mkt["r"][i] is not None and mkt["r"][i - 1] is not None and (mkt["r"][i] > LEVEL) != (mkt["r"][i - 1] > LEVEL):
            st["handled"].append("%d|%d" % (mkt["bars"][i]["end"], st["tf"]))       # a change that already happened is not traded
        already = st["running"]
        st["running"] = True
        today = ist(now, "%Y-%m-%d")
        send("🟢 SYSTEM 2 · HILEGA · %s%s\n%s\nMode: %s · %s\nCandles: %s · last closed %s = %s\nNext: waits for the next colour change\nType codes for the list" % (
            "ALREADY RUNNING" if already else "STARTED", where, LINE, T.MODE.upper(), "WATCH ONLY (no orders)" if PAUSED else "REAL TRADING",
            tfw(st["tf"]), ist(mkt["bars"][i]["t"], "%H:%M"), colour(mkt["r"][i])))
        if st.get("codes_date") != today:
            st["codes_date"] = today
            send(CODES)
        return
    if cmd == "stop":
        st["running"] = False
        tr, manual = current_trade_view(st)
        send("🔴 SYSTEM 2 · HILEGA · STOPPED%s\n%s\nNo new trades from now on.%s" % (
            where, LINE,
            ("\n⚠️ A trade is still open: %s from %s. Its stop and target stay. Type exit to close it." %
             ("BUY" if tr["side"] == 1 else "SELL", num(tr["entry"]))) if tr else ""))
        return
    if cmd in (45, 60):
        old = st["tf"]
        st["tf"] = cmd
        send("🔀 [%s] Signal candles: %s%s%s." % (tag(), "1h" if cmd == 60 else "45m", where, " (was %s)" % ("1h" if old == 60 else "45m") if old != cmd else " (no change)"))
        return
    if cmd == "reentry":
        st["reentry"] = True
        send("🔁 Re-entry armed%s: after the next TARGET hit I enter once more, same direction, at market right after (about the exit price). It is used once." % where)
        return
    tr, manual = current_trade_view(st)
    if cmd in ("sl", "target", "continue", "exit") and not tr:
        send("ℹ️ There is no open trade, so '%s' did nothing%s." % (cmd, where))
        return
    if tr.get("paper"):
        paper_command(cmd, src, api, cv, tick, st, mkt, now, tr)
        return
    if PAUSED:
        send("⛔ BOT_PAUSE is 1 (watch only): I send no order, so '%s' on your real position did nothing%s. Do it on Delta yourself, or set BOT_PAUSE to 0." % (cmd, where))
        return
    if cmd == "sl":
        if manual:
            prev = mkt["bars"][-1]                                         # the candle you entered in is still forming: the one before it is the last closed candle
            px, note = stop_level(tr["side"], tr["entry"], prev, None)
        else:
            idx = None
            for k, b in enumerate(mkt["bars"]):
                if b["end"] <= tr["opened_ts"] + 1:
                    idx = k
            prev = mkt["bars"][idx - 1] if idx and idx >= 1 else None
            px, note = stop_level(tr["side"], tr["entry"], prev, mkt["bars"][idx] if idx is not None else None)
        if tr.get("sl_id"):
            try:
                api.cancel(tr["sl_id"], pid)
            except Exception:
                pass
        line = place_sl(api, pid, tr, tick, px, note)
        if manual:
            st["manual"]["sl"] = tr["sl"]
            st["manual"]["sl_id"] = tr["sl_id"]
        send("✅ SL%s\n%s" % (where, line))
        return
    if cmd == "target":
        if tr.get("tp_id"):
            try:
                api.cancel(tr["tp_id"], pid)
            except Exception:
                pass
        line = place_target(api, pid, tr, tick)
        if manual:
            st["manual"]["tp"] = tr["tp"]
            st["manual"]["tp_id"] = tr["tp_id"]
        send("✅ TARGET%s\n%s" % (where, line))
        return
    if cmd == "continue":
        if manual:
            send("ℹ️ This is your own trade: it has no target unless you typed TARGET. Nothing to continue.")
            return
        if tr.get("tp_id"):
            try:
                api.cancel(tr["tp_id"], pid)
            except Exception as e:
                send("⚠️ Could not cancel the target order (%s). It may already be filled." % str(e)[:120])
        tr["tp_id"], tr["tp"], tr["cont"] = None, None, True
        send("➡️ CONTINUE%s: this trade will not exit at the target. It ends at the stop loss, the next colour change, or when you type exit." % where)
        return
    if cmd == "exit":
        size, _ = api.position(pid)
        if size == 0:
            send("ℹ️ Delta is already flat.")
            return
        if tr.get("sl_id") or tr.get("tp_id"):
            cancel_orders(api, pid, tr)
        else:
            for oid in (st.get("manual") or {}).get("sl_id"), (st.get("manual") or {}).get("tp_id"):
                if oid:
                    try:
                        api.cancel(oid, pid)
                    except Exception:
                        pass
        px = close_market(api, pid, size, api.last_price())
        st["reentry"] = False
        if manual:
            m = st["manual"]
            st["manual"] = None
            pts = m["side"] * (px - m["entry"])
            send("🏁 Your manual trade was closed at %.1f (%+.0f points)%s." % (px, pts, where))
        else:
            pts, wallet = book_close(st, tr, px, "exit typed" + where, now)
            send(close_text(tr, px, "exit typed" + where, pts, wallet, now) + "\n" + totals_text(st))
            send_photo(render_chart(mkt, [(tr["entry"], "entry", "#e6edf3"), (px, "exit", "#ffd54f")], "Closed by exit"), "Exit")
        return


# ============================ the signal ============================
def next_close(now, tf):
    step = tf * 60
    return (int(now) // step + 1) * step


def wait_for_close(tf):
    now = time.time()
    nxt = next_close(now, tf)
    if nxt - now > WAIT_MAX_SEC:
        return False
    print("waiting %.0f s for the %dm candle to close (%s IST)" % (nxt - now, tf, ist(nxt, "%H:%M")), flush=True)
    while time.time() < nxt:
        time.sleep(min(0.5, max(0.0, nxt - time.time())))
    end = time.time() + 25
    while time.time() < end:
        if T.candle_published(nxt - 900):
            break
        time.sleep(0.4)
    time.sleep(0.3)
    print("candle closed and published %.1f s after the close" % (time.time() - nxt), flush=True)
    return True


def handle_signal(api, pid, cv, tick, st, mkt, size, now):
    bars, r = mkt["bars"], mkt["r"]
    i = len(bars) - 1
    if i < 2 or r[i] is None or r[i - 1] is None:
        return
    red, prev_red = r[i] > LEVEL, r[i - 1] > LEVEL
    if red == prev_red:
        return
    key = "%d|%d" % (bars[i]["end"], st["tf"])
    if key in st["handled"]:
        return
    st["handled"].append(key)
    side = 1 if red else -1
    head = "%s %s SIGNAL · %s · %s–%s%s\n%s\nRSI %.1f (was %.1f) → %s · close %s" % (
        "🟢" if red else "🔴", "BUY" if red else "SELL", tfw(st["tf"]),
        ist(bars[i]["t"], "%H:%M"), ist(bars[i]["end"], "%H:%M"), " · WATCH ONLY" if PAUSED else "", LINE, r[i], r[i - 1], colour(r[i]), num(bars[i]["c"]))
    age = now - bars[i]["end"]
    if age > MAX_SIGNAL_AGE_SEC:
        send("%s\n\n⚪ Skipped: %.0f min after the close, too late. No order." % (head, age / 60.0))
        return
    if st["halted"]:
        send("%s\n\n⚪ Skipped: safety halt is on. Check Delta, then type resume." % head)
        return
    if st.get("manual"):
        send("%s\n\n⚪ Skipped: your manual trade is open. Type exit to close it." % head)
        return
    if PAUSED:
        if st["trade"] and not st["trade"].get("paper"):
            send("%s\n\n⚪ Skipped: watch only, and a real bot trade is still open. Its stop and target stay on Delta." % head)
            return
        paper_signal(api, cv, tick, st, mkt, i, side, head, now)
        return
    trade = st["trade"]
    closed = None
    if trade and trade.get("paper"):
        st["trade"] = trade = None
    if trade and trade["side"] == side:
        send("%s\n\nAlready %s. No change." % (head, "BUY" if side == 1 else "SELL"))
        return
    if trade:                                                     # colour changed against the bot's trade: cancel its orders first, then close at market
        cancel_orders(api, pid, trade)
        if size != 0:
            exit_px = close_market(api, pid, size, bars[i]["c"])
            pts, wallet = book_close(st, trade, exit_px, "colour change", now)
            closed = close_text(trade, exit_px, "colour change", pts, wallet, now)
        else:
            st["trade"] = None
        save_state(st)
    prev_bar = bars[i - 1]
    new, more = open_trade(api, pid, cv, tick, side, bars[i]["c"], now, prev_bar, bars[i], "%s colour" % colour(r[i]))
    if new:
        st["trade"] = new
    save_state(st)
    if not new:
        send((closed + "\n\n" if closed else "") + head + "\n\n" + "\n".join(more))
        return
    warn = [y for x in more for y in x.split("\n") if y.startswith("⚠️")]
    card(entry_card("🟢" if side == 1 else "🔴", side, st["tf"], bars[i], r[i], r[i - 1], bars[i]["c"], new, warn, False, mkt, st, closed),
         render_chart(mkt, trade_lines(new), "%s - entry %.1f" % (side_word(side), new["entry"])))


# ============================ one run ============================
def gather_commands(st):
    items = []
    for text in read_telegram(st):
        for part in re.split(r"[\n;,]+", text):
            c = parse_command(part)
            if c is not None:
                items.append((c, "telegram"))
            elif part.strip():
                items.append(("unknown:" + part.strip()[:30], "telegram"))
    for part in re.split(r"[\n;,]+", HG_CMD or ""):
        c = parse_command(part)
        if c is not None:
            items.append((c, "github"))
        elif part.strip():
            items.append(("unknown:" + part.strip()[:30], "github"))
    return items


def run_once(api, st):
    now = time.time()
    pid, cv, tick = api.product()
    try:
        pend = [p for p in st.get("pending", []) if now - p[2] <= PENDING_MAX_SEC]
        if len(pend) < len(st.get("pending", [])):
            send("ℹ️ Some of your earlier codes were older than %d minutes and were dropped (the bot could not reach Delta in time)." % (PENDING_MAX_SEC // 60))
        st["pending"] = pend + [[c, sr, now] for c, sr in gather_commands(st)]
        save_state(st)                                             # the Telegram offset and your typed codes are saved right away
        mkt = load_market(st["tf"])
        size = reconcile(api, pid, cv, tick, st, mkt, now)
        save_state(st)
        while st["pending"]:
            c, src = st["pending"][0][0], st["pending"][0][1]
            st["pending"] = st["pending"][1:]
            if isinstance(c, str) and c.startswith("unknown:"):
                send("❓ I did not understand '%s'. Type codes to see the list." % c[8:])
                continue
            try:
                old_tf = st["tf"]
                apply_command(c, src, api, pid, cv, tick, st, mkt, now)
                if st["tf"] != old_tf:
                    mkt = load_market(st["tf"])
                    i = len(mkt["bars"]) - 1
                    if st["running"] and mkt["r"][i] is not None and mkt["r"][i - 1] is not None and (mkt["r"][i] > LEVEL) != (mkt["r"][i - 1] > LEVEL):
                        st["handled"].append("%d|%d" % (mkt["bars"][i]["end"], st["tf"]))
            except T.Halt:
                raise
            except Exception as e:
                send("❌ Command '%s' failed: %s" % (c, str(e)[:250]))
            save_state(st)
        size, _ = api.position(pid)
        if not st["running"]:
            return
        if wait_for_close(st["tf"]):
            now = time.time()
            mkt = load_market(st["tf"])
            size = reconcile(api, pid, cv, tick, st, mkt, now)
        handle_signal(api, pid, cv, tick, st, mkt, size, now)
    except T.Halt as h:
        st["halted"] = True
        send("🛑 HALTED · system 2\n%s\n%s\nNo more orders until you type resume." % (LINE, str(h)[:300]))
    except Exception as e:
        key = "err|" + str(e)[:60]
        if key not in st["warned"]:
            st["warned"].append(key)
            send("⚠️ PROBLEM · system 2\n%s\n%s\nIP Delta sees: %s\nI retry on the next run.%s" % (
                LINE, str(e)[:250], T.outgoing_ip(api),
                (" Your typed codes are kept (up to %d min)." % (PENDING_MAX_SEC // 60)) if st.get("pending") else ""))
        else:
            print("repeat problem:", str(e)[:150], flush=True)
    finally:
        save_state(st)


# ============================ test commands ============================
def cmd_check(api):
    print("MODE:", T.MODE, "| address:", api.base, "| BOT_PAUSE:", "1 = WATCH ONLY, no orders" if PAUSED else "0 = real trading allowed")
    print("IP Delta will see:", T.outgoing_ip(api), "| via proxy" if api.proxies else "| direct")
    pid, cv, tick = api.product()
    print("Product %s: id %s, contract %s BTC, tick %s | %d contract(s) = %.3f BTC" % (T.SYMBOL, pid, cv, tick, contracts_for(cv), contracts_for(cv) * cv))
    free, total = api.available(T.WALLET_ASSET)
    print("Wallet %s: free %s / total %s" % (T.WALLET_ASSET, free, total))
    size, raw = api.position(pid)
    print("Position:", size, "| entry:", raw.get("entry_price"))
    mkt = load_market(45)
    i = len(mkt["bars"]) - 1
    print("Last closed 45m candle %s: RSI %.2f = %s" % (label(mkt["bars"][i]), mkt["r"][i], colour(mkt["r"][i])))
    mkt = load_market(60)
    i = len(mkt["bars"]) - 1
    print("Last closed 1h candle %s: RSI %.2f = %s" % (label(mkt["bars"][i]), mkt["r"][i], colour(mkt["r"][i])))
    print("Check finished: no orders were sent.")


def cmd_test_order(api):
    if PAUSED:
        print("BOT_PAUSE is 1 (watch only): the test order is not sent. Set BOT_PAUSE to 0 first.")
        return
    pid, cv, tick = api.product()
    size, _ = api.position(pid)
    if size != 0:
        raise SystemExit("The account already has a position (%g). Close it first." % size)
    if T.MODE == "live":
        send("⚠️ [LIVE] TEST ORDER: buying 1 contract, placing and cancelling a stop and a target, then selling. Cost: fees and a tiny spread.")
    api.set_leverage(pid, LEVERAGE)
    api.order("buy", 1)
    s = T.wait_position(api, pid, lambda x: x != 0)
    print("position after buy:", s)
    if s == 0:
        raise SystemExit("No position after buy.")
    _, raw = api.position(pid)
    entry = float(raw.get("entry_price") or api.last_price())
    ids = []
    for name, fn, px in (("stop", lambda p: api.stop_order("sell", 1, p), T.round_tick(entry - 600, tick)),
                         ("target", lambda p: api.target_order("sell", 1, p), T.round_tick(entry + TARGET_PTS, tick))):
        try:
            res = fn(px)
            oid = (res.get("result", {}) or {}).get("id")
            ids.append(oid)
            print("%s order placed at %.1f, id %s" % (name, px, oid))
        except Exception as e:
            print("%s ORDER PROBLEM (tell Claude this exact text): %s" % (name.upper(), e))
    for oid in ids:
        try:
            api.cancel(oid, pid)
            print("cancelled", oid)
        except Exception as e:
            print("cancel problem:", e)
    api.order("sell", abs(s), reduce_only=True)
    print("position after close:", T.wait_position(api, pid, lambda x: x == 0))
    send("🧪 [%s] Hilega test cycle finished: bought 1 contract, stop and target placed and cancelled, closed." % tag())


if __name__ == "__main__":
    api = build_api()
    if "--check" in sys.argv:
        cmd_check(api)
    elif "--test-order" in sys.argv:
        cmd_test_order(api)
    elif "--status" in sys.argv:
        s = load_state()
        print(json.dumps({k: s[k] for k in ("running", "tf", "trade", "manual", "reentry", "halted", "totals")}, indent=1))
    else:
        run_once(api, load_state())
