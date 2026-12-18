"""Replay the hourly brief and the paper trader's rules over history.

Uses the brief's own functions on 15 minute, hourly and daily OANDA candles, once
an hour, and follows the paper trader's rules: only a LIVE NOW setup, one trade
at a time, stop and first target at the broker, stop to entry at +1R (checked
hourly), one losing trade ends the Sydney day. Results are in R (1R = the risk
on the trade) after a spread cost. Research only; it never places trades.

    python -m goldbot.brief_backtest [START] [OUT.csv]
"""
import sys
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import ROOT
from .brief import key_levels, momentum, news_risk, setups, trend

SYD = ZoneInfo("Australia/Sydney")
SPREAD = 0.40          # round-trip cost in $ per oz (OANDA gold spread)


def load(name):
    df = pd.read_csv(ROOT / "data" / name, index_col=0)
    df.index = pd.to_datetime(df.index, utc=True)
    return df.sort_index()


def replay(start="2023-03-01", end=None, be=True, pad=1.0, fixed_r=None, keep=None):
    """be: move stop to entry at +1R. pad: stop distance multiplier. fixed_r: target at
    this many R instead of the next level. keep: optional filter(setup, ctx) -> bool."""
    m15, h1, d = load("xau_usd_oanda_m15.csv.gz"), load("xau_usd_oanda_1h.csv.gz"), load("xau_usd_oanda_d.csv.gz")
    mt, ht, dt = m15.index.values, h1.index.values, d.index.values
    hi, lo, cl = m15.high.to_numpy(), m15.low.to_numpy(), m15.close.to_numpy()
    hours = h1.index[(h1.index >= pd.Timestamp(start, tz="UTC"))]
    if end:
        hours = hours[hours < pd.Timestamp(end, tz="UTC")]
    trades, open_t, lost_day = [], None, None
    for t in hours:
        # the run happens just after the hour: bars that closed by t are complete
        mi = int(np.searchsorted(mt, t.to_datetime64(), "left"))      # m15 bars starting before t
        if mi < 400 or (t - m15.index[mi - 1]) > pd.Timedelta(minutes=30):
            continue
        if open_t:                                                    # manage the open trade
            o = open_t
            for j in range(o["next"], mi):
                if o["side"] == "BUY":
                    if lo[j] <= o["stop"]:
                        o["exit"], o["why"] = o["stop"], "stop"
                    elif hi[j] >= o["tp"]:
                        o["exit"], o["why"] = o["tp"], "target"
                else:
                    if hi[j] >= o["stop"]:
                        o["exit"], o["why"] = o["stop"], "stop"
                    elif lo[j] <= o["tp"]:
                        o["exit"], o["why"] = o["tp"], "target"
                if "exit" in o:
                    o["exit_time"] = m15.index[j] + pd.Timedelta(minutes=15)
                    break
            o["next"] = mi
            if "exit" in o:
                sign = 1 if o["side"] == "BUY" else -1
                o["r"] = ((o["exit"] - o["entry_px"]) * sign - SPREAD) / o["risk"]
                if o["r"] < 0:
                    lost_day = o["exit_time"].astimezone(SYD).date()
                trades.append(o)
                open_t = None
            else:
                sign = 1 if o["side"] == "BUY" else -1
                if be and not o["be"] and (cl[mi - 1] - o["entry_px"]) * sign >= o["risk"]:
                    o["stop"], o["be"] = o["entry_px"], True
                continue
        m = m15.iloc[mi - 400:mi]
        hh = h1.iloc[max(0, int(np.searchsorted(ht, t.to_datetime64(), "left")) - 300):
                     int(np.searchsorted(ht, t.to_datetime64(), "left"))]
        di = int(np.searchsorted(dt, t.to_datetime64(), "right"))     # days started by t
        dd = d.iloc[max(0, di - 80):di]
        if len(hh) < 120 or len(dd) < 30:
            continue
        price = float(m.close.iloc[-1])
        sup, res, a = key_levels(m, hh, dd, price)
        st, lt, de = trend(hh, dd.iloc[:-1])
        mom, move = momentum(m, a)
        blocked, _ = news_risk(t.to_pydatetime())
        if blocked or lost_day == t.astimezone(SYD).date():
            continue
        ss = setups(price, sup, res, a, st, 0.66, 5591, 2.0, m, mom, blocked, lt)
        live = [s for s in ss if s["status"] == "LIVE NOW" and s["ok"] and s["trade"]]
        if not live:
            continue
        s = live[0]
        sign = 1 if s["side"] == "BUY" else -1
        s["stop"] = s["zone"] - sign * pad * abs(s["zone"] - s["stop"])
        if keep and not keep(s, dict(st=st, lt=lt, a=a, hour=t.hour, price=price, de=de)):
            continue
        dist = (price - s["stop"]) * sign
        planned = abs(s["entry"] - s["stop"])
        if dist < 0.5 * planned or dist > 1.5 * planned:
            continue
        if (s["targets"][0] - price) * sign < 1.2 * dist:
            continue
        if fixed_r:
            s["targets"] = [price + sign * fixed_r * dist]
        day = m[m.index >= m.index[-1].normalize()]
        open_t = dict(time=t, side=s["side"], entry_px=price, stop=s["stop"], tp=s["targets"][0],
                      risk=dist, be=False, next=mi, st=st, lt=lt, knife=s["knife"], half=s["half"],
                      touches=s["touches"], rr=(s["targets"][0] - price) * sign / dist,
                      zone=s["zone"], atr=a, move2h=move, hour=t.hour,
                      vs_day=(price - de) / a,
                      day_pos=(price - day.low.min()) / max(day.high.max() - day.low.min(), 1e-9),
                      rng24=(hh.high.iloc[-24:].max() - hh.low.iloc[-24:].min()) / a,
                      lvl_gap=(res[0][0] - sup[0][0]) / a if sup and res else np.nan)
    return pd.DataFrame(trades).drop(columns=["next"], errors="ignore")


def summary(df, label="all"):
    if not len(df):
        return f"{label:<34} n=0"
    w = df.r > 0
    pf = df.r[w].sum() / max(-df.r[~w].sum(), 1e-9)
    eq = df.r.cumsum()
    return (f"{label:<34} n={len(df):>4}  win {w.mean():>4.0%}  avg {df.r.mean():+.2f}R  "
            f"total {df.r.sum():+7.1f}R  PF {pf:.2f}  maxDD {(eq.cummax() - eq).max():.1f}R")


if __name__ == "__main__":
    start = sys.argv[1] if len(sys.argv) > 1 else "2023-03-01"
    out = sys.argv[2] if len(sys.argv) > 2 else None
    df = replay(start)
    if out:
        df.to_csv(out, index=False)
    print(summary(df))
    for side in ("BUY", "SELL"):
        print(summary(df[df.side == side], side))
