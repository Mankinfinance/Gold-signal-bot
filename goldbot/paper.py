"""Paper-trade the hourly brief on the OANDA PRACTICE account.

Takes exactly the trades the brief calls LIVE NOW, at the brief's size, with the
stop and first target attached at the broker. It exists to find out, with no
money at risk, whether the brief's setups make money when followed to the
letter. It refuses to run on a live account.

Rules (the same ones in the brief's footer):
- only a BUY setup marked LIVE NOW (at the level, 15m rejection candle closed);
  sells are never taken (they lost under every variant of the Dec 2026 replay)
- one trade at a time, stop and target set at the broker on entry
- stop moves to entry once the trade is 1R in profit
- flat before big news, no new trades around it
- one losing trade ends the day (Sydney date)

Trades are tagged "goldbrief" so the daily strategy's own trades are never touched.
"""
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TAG = "goldbrief"
SYD = ZoneInfo("Australia/Sydney")


def _day(ts):
    return datetime.fromisoformat(ts[:19] + "+00:00").astimezone(SYD).date()


def _risk(t):
    try:
        return float(t.get("clientExtensions", {}).get("comment", "").split("risk=")[1].split()[0])
    except (IndexError, ValueError):
        return None


def run(broker, setups, a, blocked, send, now=None, state=None):
    """One pass. Returns (log string, new state). state remembers open trade ids
    so that a stop or target hit between runs gets reported once."""
    if broker.env != "practice":
        raise RuntimeError("paper trader only runs on the OANDA practice account")
    now = now or datetime.now(timezone.utc)
    state = dict(state or {})
    open_ = broker.bot_trades(TAG)
    ids = {t["id"] for t in open_}

    for tid in [i for i in state.get("open", []) if i not in ids]:      # closed since last run
        t = broker.trade(tid)
        pl = float(t.get("realizedPL", 0))
        side = "BUY" if float(t["initialUnits"]) > 0 else "SELL"
        send(f"AUTO PAPER: EXIT {side} {'profit' if pl >= 0 else 'loss'}",
             f"{abs(float(t['initialUnits'])):g} oz {side} from {float(t['price']):,.2f} closed at "
             f"{float(t.get('averageClosePrice', 0)):,.2f}. Result {pl:+,.2f} "
             f"{'(target or trailed stop)' if pl >= 0 else '(stop)'}.", "default", "robot")
    state["open"] = sorted(ids)

    if open_:
        if blocked:
            for t in open_:
                broker.close(t["id"])
            send("AUTO PAPER: EXIT before news", f"Closed {len(open_)} paper trade(s): big news is close.",
                 "default", "robot")
            state["open"] = []
            return "closed before news", state
        mid = broker.mid("XAU_USD")
        for t in open_:
            entry, long_, r = float(t["price"]), float(t["currentUnits"]) > 0, _risk(t)
            sl = float(t.get("stopLossOrder", {}).get("price", "nan"))
            gain = (mid - entry) if long_ else (entry - mid)
            behind = math.isnan(sl) or (sl < entry if long_ else sl > entry)
            if r and gain >= r and behind:
                broker.set_stop(t["id"], entry)
                return f"stop moved to entry {entry:.2f}", state
        return "holding", state

    if blocked:
        return "news block, no new trades", state
    today = now.astimezone(SYD).date()
    if any(float(t.get("realizedPL", 0)) < 0 and t.get("closeTime") and _day(t["closeTime"]) == today
           for t in broker.closed_trades(TAG)):
        return "one loss today, done for the day", state
    live = [s for s in setups if s["status"] == "LIVE NOW" and s["ok"] and s["side"] == "BUY"]
    if not live:
        return "no confirmed setup", state
    s = live[0]
    mid = broker.mid("XAU_USD")
    sign = 1 if s["side"] == "BUY" else -1
    dist = (mid - s["stop"]) * sign
    planned = abs(s["entry"] - s["stop"])
    if dist < 0.5 * planned or dist > 1.5 * planned:
        return f"price {mid:.2f} has moved too far from the entry {s['entry']:.2f}, skipped", state
    if (s["targets"][0] - mid) * sign < 1.2 * dist:
        return "reward too small from here, skipped", state
    inst = broker.instrument()
    prec = int(inst.get("tradeUnitsPrecision", 0))
    units = math.floor(s["oz"] * planned / dist * 10 ** prec) / 10 ** prec   # keep AU$ risk the same
    if units < float(inst.get("minimumTradeSize", 1)):
        return "size below OANDA minimum, skipped", state
    fill = broker.market(units * sign, dist, tag=TAG, comment=f"brief risk={dist:.2f}",
                         take_profit=s["targets"][0])
    tid = (fill.get("tradeOpened") or {}).get("tradeID")
    if tid:
        state["open"] = [tid]
    send(f"AUTO PAPER: {s['side']} opened",
         f"{units:g} oz {s['side']} at {float(fill.get('price', mid)):,.2f} (practice account).\n"
         f"Stop {s['stop']:,.0f}, target {s['targets'][0]:,.0f}, both set at the broker.",
         "default", "robot")
    return "opened", state
