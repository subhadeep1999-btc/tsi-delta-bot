"""
systems.py - ONE Telegram bot, TWO systems.

  system 1 = the TSI bot (tsi_bot.py)        system 2 = the Hilega-Milega bot (hilega_bot.py)
  Type  system 1  or  system 2  in Telegram (or in the GitHub "Run workflow" box). Only ONE system trades at a time.
  The system you pick gets all your other typed codes. System 2 (Hilega) is the default; system 1 (TSI) works when you type  system 1.
  A switch is refused while Delta has an open position (close it first), so one system never inherits the other's trade.

  Candle-cross alert (always on, both systems): when a candle (1h for system 1, the chosen 45m/1h for system 2) opens on one side of
  the daily EMA(3) HIGH or LOW line and CLOSES on the other side, you get a message and a chart image (120 candles).

Runs ONCE per call. cron-job.org calls it every 3 minutes through the GitHub workflow systems.yml.
"""
import os
import re
import sys
import json
import time

import tsi_bot as T
import hilega_bot as H

STATE_FILE = T.env("SYSTEMS_STATE_FILE", "systems_state.json")
SYS_CMD = T.env("SYS_CMD", "")                 # typed in the GitHub "Run workflow" box
ALERT_MAX_AGE = 3 * 3600                        # a candle-cross older than this is not announced

_orig_read_telegram = H.read_telegram


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("system", 2)
    return st


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=1)


def pieces(text):
    return [p.strip() for p in re.split(r"[\n;,]+", text or "") if p.strip()]


def system_word(text):
    """1, 2, 'ask' (which system?) or None."""
    t = re.sub(r"[\s_\-\.]+", "", (text or "").strip().lower().lstrip("/"))
    m = re.fullmatch(r"(?:system|sys)([12])", t)
    if m:
        return int(m.group(1))
    if t in ("system", "systems", "whichsystem", "system?"):
        return "ask"
    return None


def name_of(n):
    return "SYSTEM 1 (TSI bot)" if n == 1 else "SYSTEM 2 (Hilega-Milega bot)"


# ============================ candle crossing the daily EMA(3) high / low ============================
def cross_events(b, d):
    """b = candle, d = (EMA3 high, EMA3 low) in force when it opened. A candle that OPENS on one side of a line and CLOSES on the other."""
    out = []
    for nm, v in (("HIGH", d[0]), ("LOW", d[1])):
        if b["o"] < v < b["c"]:
            out.append(("🟢", "closed ABOVE", nm, v))
        elif b["o"] > v > b["c"]:
            out.append(("🔴", "closed BELOW", nm, v))
    return out


def cross_alerts(sst, tf):
    mkt = H.load_market(tf)
    bars = mkt["bars"]
    key = "seen_%d" % tf
    last = sst.get(key)
    sst[key] = bars[-1]["end"]
    if last is None:                                              # first time: start from now, do not announce old candles
        return
    now = time.time()
    for b in [x for x in bars if x["end"] > last][-3:]:
        d = H.daily_at(mkt, b["t"])
        if not d or now - b["end"] > ALERT_MAX_AGE:
            continue
        ev = cross_events(b, d)
        if not ev:
            continue
        lines = ["%s The %s candle %s-%s IST opened %.1f and %s the daily EMA3 %s (%.1f). Close %.1f." % (
            icon, "1h" if tf == 60 else "45m", H.ist(b["t"], "%H:%M"), H.ist(b["end"], "%H:%M"), b["o"], act, nm, v, b["c"])
            for icon, act, nm, v in ev]
        H.send("🔔 [%s] %s\n%s\nDaily EMA3: high %.1f | low %.1f | RSI(9) %.1f" % (
            T.MODE.upper(), name_of(sst["system"]).split(" (")[0], "\n".join(lines), d[0], d[1],
            next((mkt["r"][k] for k, x in enumerate(bars) if x["end"] == b["end"]), 0.0) or 0.0))
        H.send_photo(H.render_chart(mkt, [(d[0], "EMA3 high", "#ff8a80"), (d[1], "EMA3 low", "#b388ff")],
                                    "BTCUSD %s - candle crossed the daily EMA3 line" % ("1h" if tf == 60 else "45m"), mark_end=b["end"]),
                     "Candle crossed the daily EMA3 line")


def safe_cross_alerts(sst):
    try:
        tf = 60 if sst["system"] == 1 else H.load_state()["tf"]
        cross_alerts(sst, tf)
    except Exception as e:                                        # an alert problem must never disturb trading
        print("cross alert problem:", str(e)[:200], flush=True)


# ============================ routing ============================
HINT_CODES = ("start", "stop", "sl", "target", "continue", "reentry", "exit", "resume")


def route(sst, api, items):
    """items = [(text, source)]. Handles system switching and returns the rest [(text, source)]."""
    rest = []
    for text, src in items:
        w = system_word(text)
        where = "" if src == "telegram" else " (typed in GitHub)"
        if w == "ask":
            H.send("ℹ️ %s is ON%s. Type system 1 or system 2 to change." % (name_of(sst["system"]), ""))
            continue
        if w in (1, 2):
            if w == sst["system"]:
                if w == 2 and not H.load_state()["running"]:
                    H.send("ℹ️ %s is already selected%s. Starting it now." % (name_of(2), where))
                    rest.insert(0, ("start", src))
                else:
                    H.send("ℹ️ %s is already ON." % name_of(w))
                continue
            pid, cv, tick = api.product()
            size, _ = api.position(pid)
            if size != 0:
                H.send("⛔ Not switched. Delta has an open position (%g contract(s)). Close it first (system 2: type exit; system 1: close it on Delta), "
                       "then type system %d.%s" % (size, w, where))
                continue
            sst["system"] = w
            sst["kb_removed"] = False
            save_state(sst)
            if w == 2:
                H.send("🔁 %s is now ON%s. System 1 (TSI) is OFF." % (name_of(2), where))
                rest.insert(0, ("start", src))                    # starts Hilega, sends the codes once a day
            else:
                hs = H.load_state()
                hs["running"] = False
                H.save_state(hs)
                H.send("🔁 %s is now ON%s. System 2 (Hilega) is OFF." % (name_of(1), where))
            continue
        c = H.parse_command(text)
        if c == "codes":
            H.send(H.CODES)
            continue
        if sst["system"] == 1 and c in HINT_CODES:
            H.send("ℹ️ '%s' works in system 2 only. System 1 (TSI) is ON now. Type system 2 first." % text.strip()[:30])
            continue
        rest.append((text, src))
    return rest


def remove_buttons(sst):
    """The TSI bot left two buttons (TSI 1h / TSI 45m) under the chat. System 2 is typed only, so they are removed once."""
    if sst.get("kb_removed") or sst["system"] != 2:
        return
    try:
        import requests
        r = requests.post("https://api.telegram.org/bot%s/sendMessage" % H.TG_TOKEN, timeout=20,
                          json={"chat_id": H.TG_CHAT_ID, "text": "⌨️ The TSI buttons are removed. Everything is typed now. Type codes for the list.",
                                "reply_markup": {"remove_keyboard": True}})
        sst["kb_removed"] = bool(r.json().get("ok"))
    except Exception as e:
        print("could not remove buttons:", str(e)[:100], flush=True)


def main():
    api = H.build_api()
    if "--check" in sys.argv:
        H.cmd_check(api)
        return
    if "--test-order" in sys.argv:
        H.cmd_test_order(api)
        return
    sst = load_state()
    items = []
    for text in _orig_read_telegram(sst):
        items += [(p, "telegram") for p in pieces(text)]
    save_state(sst)                                                # the Telegram offset is saved right away
    items += [(p, "github") for p in pieces(SYS_CMD)]
    try:
        rest = route(sst, api, items)
    except Exception as e:
        H.send("❌ Could not switch system: %s" % str(e)[:250])
        rest = [(t, s) for t, s in items if system_word(t) is None]
    save_state(sst)
    safe_cross_alerts(sst)
    remove_buttons(sst)
    save_state(sst)
    if sst["system"] == 2:
        H.read_telegram = lambda st: [t for t, s in rest if s == "telegram"]
        H.HG_CMD = ";".join(t for t, s in rest if s == "github")
        H.run_once(api, H.load_state())
    else:
        T.read_telegram = lambda st: [t for t, s in rest]
        T.allocation()
        pid, cv, tick = api.product()
        T.run_once(api, pid, cv, tick, T.load_state())
    safe_cross_alerts(sst)                                         # a candle that closed while the system waited
    save_state(sst)


if __name__ == "__main__":
    main()
