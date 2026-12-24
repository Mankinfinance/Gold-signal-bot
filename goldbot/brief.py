"""Hourly market brief for manual Plus500 trading.

Reads gold prices from OANDA (read-only), finds the nearby support and
resistance levels, and writes a short plan to state/brief.md: trend, levels,
and one buy idea and one sell idea with entry, stop, targets and a position
size for your account. When price reaches a setup's entry zone it also sends a
phone alert (ntfy / Telegram, if configured), at most once per setup.

It never places trades. Levels come from OANDA spot, which sits within a dollar
or two of Plus500's gold price.
"""
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from . import ROOT, load_config
from .indicators import atr, ema
from .oanda import HOSTS, retryable

STATE = ROOT / "state"
MD, JS = STATE / "brief.md", STATE / "brief.json"


# ---------- data ----------

def _candles(tok, env, inst, gran, count, tries=6):
    for i in range(tries):              # OANDA practice throws the odd 504 and random 401s
        try:
            r = requests.get(f"{HOSTS[env]}/v3/instruments/{inst}/candles", timeout=30,
                             headers={"Authorization": f"Bearer {tok}"},
                             params={"granularity": gran, "price": "M", "count": count})
            if not retryable(r.status_code):
                break
        except requests.RequestException:
            if i == tries - 1:
                raise
        if i < tries - 1:
            time.sleep(3 * (i + 1))
    r.raise_for_status()
    rows = [(c["time"], *(float(c["mid"][k]) for k in "ohlc"), c["complete"])
            for c in r.json()["candles"]]
    df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "complete"])
    df["t"] = pd.to_datetime(df.t, utc=True)
    return df.set_index("t")


def fetch(env="practice"):
    tok = os.environ["OANDA_TOKEN"]
    m15 = _candles(tok, env, "XAU_USD", "M15", 400)
    h1 = _candles(tok, env, "XAU_USD", "H1", 300)
    d = _candles(tok, env, "XAU_USD", "D", 80)
    try:
        audusd = float(_candles(tok, env, "AUD_USD", "M15", 2).close.iloc[-1])
    except Exception:
        audusd = 0.66
    return m15, h1, d, audusd


# ---------- analysis (pure functions, unit tested) ----------

def swings(df, k=3):
    """Swing highs/lows: a bar whose high (low) is the extreme of k bars each side."""
    h, l = df.high.to_numpy(), df.low.to_numpy()
    out = []
    for i in range(k, len(df) - k):
        if h[i] == h[i - k:i + k + 1].max():
            out.append(h[i])
        if l[i] == l[i - k:i + k + 1].min():
            out.append(l[i])
    return out


def cluster(levels, tol):
    """Merge levels closer than tol. Returns [(price, touches)] sorted by price."""
    out = []
    for p in sorted(levels):
        if out and p - out[-1][0][-1] <= tol:
            out[-1][0].append(p)
        else:
            out.append([[p]])
    return [(float(np.mean(g[0])), len(g[0])) for g in out]


def key_levels(m15, h1, d, price):
    a = float(atr(h1).iloc[-1])
    lv = swings(h1.iloc[-120:])                       # ~5 trading days of hourly swings
    day = m15[m15.index >= m15.index[-1].normalize()]
    if len(day):
        lv += [day.high.max(), day.low.min()]         # today so far (UTC)
    if len(d) >= 2:
        lv += [d.high.iloc[-2], d.low.iloc[-2]]       # previous day
    lv += [float(r) for r in np.arange(math.floor(price / 50) * 50 - 100,
                                       price + 150, 50)]  # round numbers
    lv = [x for x in lv if abs(x - price) <= 8 * a]
    cl = cluster(lv, max(0.35 * a, 3.0))
    gap = 0.15 * a
    sup = sorted([c for c in cl if c[0] < price - gap], key=lambda c: -c[0])[:3]
    res = sorted([c for c in cl if c[0] > price + gap], key=lambda c: c[0])[:3]
    return sup, res, a


def trend(h1, d):
    c = h1.close
    e20, e50 = float(ema(c, 20).iloc[-1]), float(ema(c, 50).iloc[-1])
    px = float(c.iloc[-1])
    # price must also sit on the right side of the fast average, so a sharp
    # reversal reads "mixed" within a few hours instead of staying "up" all day
    if e20 > e50 and px > e20:
        st = "up"
    elif e20 < e50 and px < e20:
        st = "down"
    else:
        st = "mixed"
    de = float(ema(d.close, 20).iloc[-1])
    lt = "up" if float(d.close.iloc[-1]) > de else "down"
    return st, lt, de


def momentum(m15, a, bars=8, fast=1.5):
    """Net move over the last 2 hours of closed 15m bars, in $ and as a label.
    A move of 1.5 hourly ATRs or more with no real pause is a fast market."""
    c = m15.close.iloc[-(bars + 1):]
    if len(c) < 2 or not a:
        return None, 0.0
    move = float(c.iloc[-1] - c.iloc[0])
    return ("down" if move <= -fast * a else "up" if move >= fast * a else None), move


def rejection(m15, zone, side, a, look=3):
    """True when one of the last closed 15m bars tested the zone and was pushed
    back: for a buy, a low at the zone, a green close in the top half of the
    bar, back above the zone, and the bar after it (if any) has not undercut it."""
    b = m15.iloc[-look:]
    tol = 0.3 * a
    for i in range(len(b)):
        o, h, l, c = (float(b[k].iloc[i]) for k in ("open", "high", "low", "close"))
        rng = h - l
        if rng <= 0:
            continue
        later = b.iloc[i + 1:]
        if side == "BUY":
            if (l <= zone + tol and c > o and c >= l + 0.5 * rng and c > zone - tol
                    and (later.empty or float(later.low.min()) >= l)):
                return True
        else:
            if (h >= zone - tol and c < o and c <= h - 0.5 * rng and c < zone + tol
                    and (later.empty or float(later.high.max()) <= h)):
                return True
    return False


def first_friday_jobs(now):
    """US jobs report: 08:30 New York on the first Friday of the month."""
    ny = ZoneInfo("America/New_York")
    out = []
    for add in (0, 1):
        y, m = now.year + (now.month + add - 1) // 12, (now.month + add - 1) % 12 + 1
        d = datetime(y, m, 1, 8, 30, tzinfo=ny)
        d += timedelta(days=(4 - d.weekday()) % 7)
        out.append((d.astimezone(timezone.utc), "US jobs report"))
    return out


def news_risk(now, extra=(), before_h=3.0, after_h=0.75, heads_up_h=24.0):
    """Returns (blocked, line). Blocked from 3h before to 45m after a big release."""
    ev = first_friday_jobs(now)
    for e in extra:
        try:
            t = datetime.fromisoformat(str(e["time"]).replace("Z", "+00:00"))
            ev.append((t if t.tzinfo else t.replace(tzinfo=timezone.utc), e.get("name", "news")))
        except Exception:
            continue
    for t, name in sorted(ev):
        h = (t - now).total_seconds() / 3600
        if -after_h <= h <= before_h:
            return True, (f"NEWS RISK: {name} at {t:%a %H:%M} UTC. No new trades and be flat "
                          "before it; gold can jump $40 and stops can slip.")
        if before_h < h <= heads_up_h:
            return False, f"Heads up: {name} at {t:%a %H:%M} UTC. Be flat before it."
    return False, None


def size(stop_usd, price, audusd, acct_aud, risk_pct, unit=0.15, margin_pct=5.0, max_margin=30):
    risk_aud = acct_aud * risk_pct / 100
    oz = risk_aud * audusd / stop_usd
    cap = acct_aud * max_margin / 100 * audusd / (price * margin_pct / 100)
    oz = math.floor(min(oz, cap) / unit) * unit
    return round(oz, 2), round(oz * stop_usd / audusd)


def setups(price, sup, res, a, st, audusd, acct_aud, risk_pct, m15=None, mom=None, blocked=False, lt=None):
    """One buy-the-dip and one sell-the-rally idea at the nearest levels.

    A setup is only LIVE NOW when price is at the level AND a 15m rejection
    candle has printed there. Touching a level is "at level", not a signal.
    Buying into a fast fall (or selling into a fast rise) is cut to half size.
    A range narrower than one hourly ATR, or a big news release, blocks LIVE.

    Rules from the Dec 2026 replay of 3.8 years of 15 minute data (brief_backtest):
    the stop is 1.2 ATR (min $12) beyond the level, double the old distance; a
    trade in the direction of the daily trend is half size (that group did worst);
    sells lost under every variant, so a SELL is a level to watch, never a trade."""
    out = []
    pad = max(1.2 * a, 12.0)
    tight = bool(sup and res and res[0][0] - sup[0][0] < 1.0 * a)
    for side, lvl, beyond, nxt in (("BUY", sup, -1, res), ("SELL", res, 1, sup)):
        if not lvl:
            continue
        zone = lvl[0][0]
        entry = zone - beyond * 0.1 * a
        stop = zone + beyond * pad
        risk = abs(entry - stop)
        # aim past nearby clutter: first targets worth at least 1.5x the risk
        far = [t[0] for t in nxt if abs(t[0] - entry) >= 1.5 * risk]
        tgts = (far or [t[0] for t in nxt[-1:]])[:2]
        if not tgts:
            continue
        rr = abs(tgts[0] - entry) / risk
        with_trend = (side == "BUY" and st == "up") or (side == "SELL" and st == "down")
        knife = (side == "BUY" and mom == "down") or (side == "SELL" and mom == "up")
        with_daily = (side == "BUY" and lt == "up") or (side == "SELL" and lt == "down")
        mult = 1.0 if (with_trend or st == "mixed") and not knife and not with_daily else 0.5
        oz, risk_aud = size(risk, price, audusd, acct_aud, risk_pct * mult)
        dist = abs(price - zone)
        confirmed = m15 is not None and rejection(m15, zone, side, a)
        if dist > 1.0 * a:
            status = "waiting"
        elif dist > 0.3 * a:
            status = "near"
        elif blocked:
            status = "at level, NO TRADE (news)"
        elif tight:
            status = "at level, NO TRADE (tight range, wait for a break)"
        elif confirmed:
            status = "LIVE NOW"
        elif knife:
            status = ("at level, NOT CONFIRMED (falling fast, wait for a rejection candle)"
                      if side == "BUY" else
                      "at level, NOT CONFIRMED (rising fast, wait for a rejection candle)")
        else:
            status = "at level, NOT CONFIRMED (wait for a rejection candle)"
        out.append(dict(side=side, zone=round(zone, 2), entry=round(entry, 2),
                        stop=round(stop, 2), targets=[round(t, 2) for t in tgts],
                        rr=round(rr, 1), oz=oz, risk_aud=risk_aud,
                        aud_per_usd=round(oz / audusd), with_trend=with_trend,
                        with_daily=with_daily, trade=side == "BUY",
                        half=mult < 1, knife=knife, confirmed=confirmed,
                        status=status, touches=lvl[0][1],
                        ok=rr >= 1.5 and oz > 0))
    return out


def render(now, price, st, lt, de, sup, res, a, ss, acct_aud, risk_pct, mom=None, move=0.0, news=None):
    f = lambda x: f"{x:,.0f}"
    lines = [f"**Gold brief {now:%a %d %b %H:%M} UTC**",
             f"Price {price:,.2f} | short-term trend {st.upper()} | daily trend {lt} "
             f"(20-day avg {f(de)}) | typical hourly move ${a:.0f}",
             "Resistance: " + (", ".join(f(p) + ("*" if n > 1 else "") for p, n in res) or "none close"),
             "Support: " + (", ".join(f(p) + ("*" if n > 1 else "") for p, n in sup) or "none close")]
    if mom:
        lines.append(f"Momentum: {'FALLING' if mom == 'down' else 'RISING'} FAST "
                     f"(${abs(move):.0f} in 2h). Do not {'buy' if mom == 'down' else 'sell'} "
                     "a level just because price touched it.")
    if news:
        lines.append(news)
    if sup and res and res[0][0] - sup[0][0] < 1.0 * a:
        lines.append(f"Tight range {f(sup[0][0])} to {f(res[0][0])}: no edge inside it, wait for a break.")
    for s in ss:
        tag = ("against a fast move, half size" if s.get("knife") else
               "with daily trend, half size" if s.get("with_daily") else
               "with trend" if s["with_trend"] else
               "counter-trend, half size" if s["half"] else "range")
        if not s.get("trade", True):
            lines.append(f"- SELL level {f(s['zone'])}: watch only, not traded "
                         f"(next levels below {' / '.join(f(t) for t in s['targets'])})")
            continue
        if not s["ok"]:
            lines.append(f"- {s['side']} near {f(s['zone'])}: skip, reward too small (R:R {s['rr']})")
            continue
        lines.append(
            f"- {s['side']} {s['status']} ({tag}): entry {f(s['entry'])}, stop {f(s['stop'])}, "
            f"targets {' / '.join(f(t) for t in s['targets'])} (R:R {s['rr']}), "
            f"{s['oz']} oz = AU${s['aud_per_usd']}/$1, risk ~AU${s['risk_aud']}")
    lines.append(f"Sizing: {risk_pct}% of AU${acct_aud:,.0f}. * = level tested more than once. "
                 "LIVE NOW means price is at the level and a 15m rejection candle has closed there. "
                 "Stop goes on at entry. One loss ends the day.")
    lines.append("Paper test only. Replayed over 3.8 years these setups lost money when traded "
                 "mechanically: treat them as levels to watch, not trade advice.")
    return "\n".join(lines)


# ---------- run ----------

def main():
    cfg = load_config()
    b = cfg.get("brief", {})
    acct, risk_pct = float(b.get("account_aud", cfg["account_balance_aud"])), float(b.get("risk_pct", 2.0))
    env = b.get("oanda_environment", "practice")
    now = datetime.now(timezone.utc)
    m15, h1, d, audusd = fetch(env)
    last = m15.index[-1]
    if now - last > pd.Timedelta(hours=2):
        MD.write_text(f"**Gold brief {now:%a %d %b %H:%M} UTC**\nMarket closed "
                      f"(last price {m15.close.iloc[-1]:,.2f} at {last:%a %H:%M} UTC).")
        print(MD.read_text())
        return
    price = float(m15.close.iloc[-1])
    h1c = h1[h1.complete]
    sup, res, a = key_levels(m15, h1c, d, price)
    st, lt, de = trend(h1c, d[d.complete])
    m15c = m15[m15.complete]
    mom, move = momentum(m15c, a)
    blocked, news = news_risk(now, b.get("events", []))
    ss = setups(price, sup, res, a, st, audusd, acct, risk_pct, m15c, mom, blocked, lt)
    MD.write_text(render(now, price, st, lt, de, sup, res, a, ss, acct, risk_pct, mom, move, news))
    print(MD.read_text())

    prev = json.loads(JS.read_text()) if JS.exists() else {}
    alerted = prev.get("alerted", {})
    cutoff = (now - pd.Timedelta(hours=8)).isoformat()
    alerted = {k: v for k, v in alerted.items() if v > cutoff}
    for s in ss:
        key = f"{s['side']}@{round(s['zone'] / 5) * 5}"
        if s["status"] == "LIVE NOW" and s["ok"] and s["trade"] and key not in alerted:
            from .notify import send
            body = (f"Gold {price:,.2f} is at the {s['side'].lower()} zone {s['zone']:,.0f}.\n"
                    f"A 15m rejection candle has closed there. Entry {s['entry']:,.0f}, stop {s['stop']:,.0f}, "
                    f"targets {' / '.join(f'{t:,.0f}' for t in s['targets'])}.\n"
                    f"Size {s['oz']} oz (AU${s['aud_per_usd']} per $1), risk ~AU${s['risk_aud']}.")
            try:
                send(f"Gold setup: {s['side']} confirmed", body, "high", "bell")
            except Exception as e:
                print("alert failed:", e)
            alerted[key] = now.isoformat()
    paper = prev.get("paper", {})
    pt = b.get("paper_trade", {})
    if pt.get("enabled") and os.getenv("OANDA_ACCOUNT_ID"):
        from . import paper as paper_mod
        from .notify import send
        from .oanda import Oanda
        try:
            log, paper = paper_mod.run(Oanda(os.environ["OANDA_TOKEN"], os.environ["OANDA_ACCOUNT_ID"],
                                             "practice"), ss, a, blocked, send, now, paper)
            print("paper trader:", log)
        except Exception as e:
            print("paper trader failed:", e)
    JS.write_text(json.dumps(dict(time=now.isoformat(), price=price, trend=st, daily=lt, paper=paper,
                                  atr=round(a, 2), momentum=mom, move_2h=round(move, 2),
                                  news=news, support=sup, resistance=res,
                                  setups=ss, alerted=alerted), indent=2, default=float))


if __name__ == "__main__":
    main()
