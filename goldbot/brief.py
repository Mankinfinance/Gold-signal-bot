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
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

from . import ROOT, load_config
from .indicators import atr, ema
from .oanda import HOSTS

STATE = ROOT / "state"
MD, JS = STATE / "brief.md", STATE / "brief.json"


# ---------- data ----------

def _candles(tok, env, inst, gran, count):
    r = requests.get(f"{HOSTS[env]}/v3/instruments/{inst}/candles", timeout=30,
                     headers={"Authorization": f"Bearer {tok}"},
                     params={"granularity": gran, "price": "M", "count": count})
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
    if e20 > e50 and px > e50:
        st = "up"
    elif e20 < e50 and px < e50:
        st = "down"
    else:
        st = "mixed"
    de = float(ema(d.close, 20).iloc[-1])
    lt = "up" if float(d.close.iloc[-1]) > de else "down"
    return st, lt, de


def size(stop_usd, price, audusd, acct_aud, risk_pct, unit=0.15, margin_pct=5.0, max_margin=30):
    risk_aud = acct_aud * risk_pct / 100
    oz = risk_aud * audusd / stop_usd
    cap = acct_aud * max_margin / 100 * audusd / (price * margin_pct / 100)
    oz = math.floor(min(oz, cap) / unit) * unit
    return round(oz, 2), round(oz * stop_usd / audusd)


def setups(price, sup, res, a, st, audusd, acct_aud, risk_pct):
    """One buy-the-dip and one sell-the-rally idea at the nearest levels."""
    out = []
    pad = max(0.6 * a, 6.0)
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
        mult = 1.0 if with_trend or st == "mixed" else 0.5
        oz, risk_aud = size(risk, price, audusd, acct_aud, risk_pct * mult)
        dist = abs(price - zone)
        status = ("LIVE NOW" if dist <= 0.3 * a else
                  "near" if dist <= 1.0 * a else "waiting")
        out.append(dict(side=side, zone=round(zone, 2), entry=round(entry, 2),
                        stop=round(stop, 2), targets=[round(t, 2) for t in tgts],
                        rr=round(rr, 1), oz=oz, risk_aud=risk_aud,
                        aud_per_usd=round(oz / audusd), with_trend=with_trend,
                        half=mult < 1, status=status, touches=lvl[0][1],
                        ok=rr >= 1.5 and oz > 0))
    return out


def render(now, price, st, lt, de, sup, res, a, ss, acct_aud, risk_pct):
    f = lambda x: f"{x:,.0f}"
    lines = [f"**Gold brief {now:%a %d %b %H:%M} UTC**",
             f"Price {price:,.2f} | short-term trend {st.upper()} | daily trend {lt} "
             f"(20-day avg {f(de)}) | typical hourly move ${a:.0f}",
             "Resistance: " + (", ".join(f(p) + ("*" if n > 1 else "") for p, n in res) or "none close"),
             "Support: " + (", ".join(f(p) + ("*" if n > 1 else "") for p, n in sup) or "none close")]
    for s in ss:
        tag = "with trend" if s["with_trend"] else ("counter-trend, half size" if s["half"] else "range")
        if not s["ok"]:
            lines.append(f"- {s['side']} near {f(s['zone'])}: skip, reward too small (R:R {s['rr']})")
            continue
        lines.append(
            f"- {s['side']} {s['status']} ({tag}): entry {f(s['entry'])}, stop {f(s['stop'])}, "
            f"targets {' / '.join(f(t) for t in s['targets'])} (R:R {s['rr']}), "
            f"{s['oz']} oz = AU${s['aud_per_usd']}/$1, risk ~AU${s['risk_aud']}")
    lines.append(f"Sizing: {risk_pct}% of AU${acct_aud:,.0f}. * = level tested more than once. "
                 "Only take a setup when price reaches its entry and shows a rejection candle.")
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
    ss = setups(price, sup, res, a, st, audusd, acct, risk_pct)
    MD.write_text(render(now, price, st, lt, de, sup, res, a, ss, acct, risk_pct))
    print(MD.read_text())

    prev = json.loads(JS.read_text()) if JS.exists() else {}
    alerted = prev.get("alerted", {})
    cutoff = (now - pd.Timedelta(hours=8)).isoformat()
    alerted = {k: v for k, v in alerted.items() if v > cutoff}
    for s in ss:
        key = f"{s['side']}@{round(s['zone'] / 5) * 5}"
        if s["status"] == "LIVE NOW" and s["ok"] and key not in alerted:
            from .notify import send
            body = (f"Gold {price:,.2f} is at the {s['side'].lower()} zone {s['zone']:,.0f}.\n"
                    f"Entry {s['entry']:,.0f} after a rejection candle, stop {s['stop']:,.0f}, "
                    f"targets {' / '.join(f'{t:,.0f}' for t in s['targets'])}.\n"
                    f"Size {s['oz']} oz (AU${s['aud_per_usd']} per $1), risk ~AU${s['risk_aud']}.")
            try:
                send(f"Gold setup: {s['side']} zone reached", body, "high", "bell")
            except Exception as e:
                print("alert failed:", e)
            alerted[key] = now.isoformat()
    JS.write_text(json.dumps(dict(time=now.isoformat(), price=price, trend=st, daily=lt,
                                  atr=round(a, 2), support=sup, resistance=res,
                                  setups=ss, alerted=alerted), indent=2, default=float))


if __name__ == "__main__":
    main()
