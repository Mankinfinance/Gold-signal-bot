"""Mechanical tests on synthetic prices. These check the code is correct, they
say nothing about whether any strategy makes money."""
import json

import numpy as np
import pandas as pd
import pytest

import goldbot
from goldbot import engine, live, research
from goldbot import strategies as st

COSTS = dict(spread_usd=0.66, slippage_usd=0.3, overnight_funding_pct=0.0326)


def synth(n=24 * 400, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    drift = np.repeat(rng.normal(0, 0.4, n // 500 + 1), 500)[:n]
    c = 3000 + np.cumsum(drift + rng.normal(0, 4, n))
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) + rng.uniform(0, 3, n)
    l = np.minimum(o, c) - rng.uniform(0, 3, n)
    return pd.DataFrame(dict(open=o, high=h, low=l, close=c), index=idx)


def bars(rows):
    idx = pd.date_range("2025-01-06 00:00", periods=len(rows), freq="1h", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def flags(n, at):
    s = pd.Series(False, index=range(n))
    for i in at:
        s[i] = True
    return s


def test_long_hits_target_next_bar_fill():
    # 20 quiet bars so ATR exists, then a long signal and a rally
    rows = [(100, 101, 99, 100)] * 20 + [(100, 101, 99, 100), (100, 106, 100, 105)]
    df = bars(rows)
    n = len(df)
    sigs = [flags(n, [19]), flags(n, []), flags(n, []), flags(n, [])]
    sigs = [s.set_axis(df.index) for s in sigs]
    t, pos, _ = engine.run(df, sigs, stop_atr=1.0, rr=2.0, trail=False, costs=COSTS)
    assert len(t) == 1
    tr = t.iloc[0]
    assert tr.entry == 100  # filled at next open, not signal close
    assert tr.reason == "target"
    assert tr.r == pytest.approx((4 - 0.96) / 2, rel=1e-3)  # ATR=2 so risk=2, target=+4


def test_stop_wins_when_both_touched_and_gap_fills_worse():
    rows = [(100, 101, 99, 100)] * 20 + [(100, 101, 99, 100), (100, 110, 90, 100)]
    df = bars(rows)
    n = len(df)
    sigs = [s.set_axis(df.index) for s in
            [flags(n, [19]), flags(n, []), flags(n, []), flags(n, [])]]
    t, _, _ = engine.run(df, sigs, 1.0, 2.0, False, COSTS)
    assert t.iloc[0].reason == "stop"
    rows = [(100, 101, 99, 100)] * 21 + [(90, 91, 89, 90)]
    df = bars(rows)
    t, _, _ = engine.run(df, sigs, 1.0, 2.0, False, COSTS)
    assert t.iloc[0].reason == "stop_gap" and t.iloc[0].exit == 90


def test_signals_are_causal():
    df = synth(3000)
    for fam, (_, grid) in st.FAMILIES.items():
        p = {k: v for k, v in grid[0].items() if k not in ("stop_atr", "rr", "trail")}
        full = st.signals(fam, df, p)
        cut = st.signals(fam, df.iloc[:2000], p)
        for a, b in zip(full, cut):
            assert (a.iloc[:2000] == b).all(), fam


def test_research_and_live_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(goldbot, "ROOT", tmp_path)
    monkeypatch.setattr(research, "ROOT", tmp_path)
    monkeypatch.setattr(live, "STATE", tmp_path / "state")
    monkeypatch.setattr(live, "LIVE", tmp_path / "state" / "live.json")
    monkeypatch.setattr(live, "LEDGER", tmp_path / "state" / "ledger.csv")
    monkeypatch.setattr(live, "fetch_last_price", lambda s: 0.65)
    cfg = json.loads((goldbot.Path(__file__).resolve().parent.parent / "config.json").read_text())
    cfg.pop("fixed_champion", None)
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    df = synth()
    out = research.main(hourly=df, log=lambda *a: None)
    assert (tmp_path / "reports" / "report.md").exists()
    # force a champion on so the live path is exercised regardless of verdict
    out["enabled"] = True
    out["champion"] = dict(tf="1h", family="supertrend_flip",
                           params=st.FAMILIES["supertrend_flip"][1][0])
    (tmp_path / "state" / "champion.json").write_text(json.dumps(out))
    sent = []
    monkeypatch.setattr(live, "send", lambda *a, **k: sent.append(a[0]))
    for end in range(len(df) - 300, len(df), 1):
        sub = df.iloc[:end]
        live.main(now=sub.index[-1] + pd.Timedelta(minutes=62), hourly=sub)
    assert any("BUY" in s or "SELL" in s or "FLIP" in s for s in sent)
    assert any("EXIT" in s or "FLIP" in s or "stop" in s for s in sent)


def test_sizing_respects_units_and_risk():
    cfg = goldbot.load_config()
    oz, units, risk_aud, margin = live.size_position(cfg, stop_usd=30, price=3670, audusd=0.65)
    assert oz == pytest.approx(units * 0.15)
    assert risk_aud <= cfg["account_balance_aud"] * cfg["risk_pct_per_trade"] / 100 + 1e-6


def test_demo_trades_but_no_alerts_when_gates_fail(tmp_path, monkeypatch):
    for mod in (goldbot,):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(live, "STATE", tmp_path / "state")
    monkeypatch.setattr(live, "LIVE", tmp_path / "state" / "live.json")
    monkeypatch.setattr(live, "LEDGER", tmp_path / "state" / "ledger.csv")
    monkeypatch.setattr(live, "fetch_last_price", lambda s: 0.65)
    cfg = json.loads((goldbot.Path(__file__).resolve().parent.parent / "config.json").read_text())
    cfg["auto_trade"].update(enabled=True, environment="practice", demo_trades_when_gates_fail=True)
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "champion.json").write_text(json.dumps(dict(
        enabled=False, reasons=["drawdown"], champion=dict(
            tf="1h", family="supertrend_flip", params=st.FAMILIES["supertrend_flip"][1][0]))))
    sent, synced = [], []
    monkeypatch.setattr(live, "send", lambda *a, **k: sent.append(a[0]))
    monkeypatch.setattr(live, "auto_trade", lambda c, d: synced.append(d))
    df = synth()
    for end in range(len(df) - 200, len(df)):
        sub = df.iloc[:end]
        live.main(now=sub.index[-1] + pd.Timedelta(minutes=62), hourly=sub)
    assert sent == []                      # no Plus500 alerts
    assert any(d is not None for d in synced)  # but demo got positions to mirror
    # live account must never trade ungated
    cfg["auto_trade"]["environment"] = "live"
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    synced.clear()
    live.main(now=df.index[-1] + pd.Timedelta(minutes=62), hourly=df)
    assert all(d is None for d in synced)


def test_scale_out_banks_half_then_breakeven():
    # ATR=2 -> risk 2. Bar 21 rallies to +1R (102), bar 22 falls back to entry.
    rows = [(100, 101, 99, 100)] * 21 + [(100, 102.5, 100, 102), (102, 102, 99.5, 100)]
    df = bars(rows)
    n = len(df)
    sigs = [s.set_axis(df.index) for s in
            [flags(n, [19]), flags(n, []), flags(n, []), flags(n, [])]]
    t, _, _ = engine.run(df, sigs, 1.0, 0, False, {**COSTS, "overnight_funding_pct": 0}, partial_r=1.0)
    assert len(t) == 1 and t.iloc[0].reason == "stop" and t.iloc[0].exit == 100
    assert t.iloc[0].r == pytest.approx((0.5 * 2 - 0.96) / 2, rel=1e-3)


def test_fixed_daily_champion_runs_live(tmp_path, monkeypatch):
    monkeypatch.setattr(goldbot, "ROOT", tmp_path)
    monkeypatch.setattr(research, "ROOT", tmp_path)
    monkeypatch.setattr(live, "STATE", tmp_path / "state")
    monkeypatch.setattr(live, "LIVE", tmp_path / "state" / "live.json")
    monkeypatch.setattr(live, "LEDGER", tmp_path / "state" / "ledger.csv")
    monkeypatch.setattr(live, "fetch_last_price", lambda s: 0.65)
    cfg = json.loads((goldbot.Path(__file__).resolve().parent.parent / "config.json").read_text())
    assert cfg["fixed_champion"]["tf"] == "1d"
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    df = synth(24 * 700)
    out = research.main(hourly=df, log=lambda *a: None)
    assert out["fixed"] and not out["enabled"] and out["champion"]["tf"] == "1d"
    synced = []
    monkeypatch.setattr(live, "auto_trade", lambda c, d: synced.append(d))
    monkeypatch.setattr(live, "send", lambda *a, **k: None)
    for end in range(len(df) - 24 * 120, len(df), 24):   # one run per simulated day
        sub = df.iloc[:end]
        live.main(now=sub.index[-1] + pd.Timedelta(minutes=62), hourly=sub)
    assert synced, "daily bars must not be skipped as stale"
    assert any(d is not None for d in synced)


def test_long_only_never_shorts():
    df = synth(3000)
    p = dict(st.FAMILIES["donchian_breakout"][1][0])
    sig_p = {k: v for k, v in p.items() if k not in ("stop_atr", "rr", "trail")}
    le, se, lx, sx = st.signals("donchian_breakout", df, {**sig_p, "long_only": True})
    assert not se.any()
    t, _, _ = engine.run(df, [le, se, lx, sx], 2.0, 0, True, COSTS)
    assert (t.direction == 1).all()


def test_brief_levels_and_setups():
    from goldbot import brief
    h1 = synth(n=24 * 30, seed=3)
    h1["complete"] = True
    d = h1.resample("1D").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    d["complete"] = True
    price = float(h1.close.iloc[-1])
    sup, res, a = brief.key_levels(h1, h1, d, price)
    assert sup and res and a > 0
    assert all(p < price for p, _ in sup) and all(p > price for p, _ in res)
    assert [p for p, _ in sup] == sorted([p for p, _ in sup], reverse=True)
    st, lt, _ = brief.trend(h1, d)
    ss = brief.setups(price, sup, res, a, st, 0.66, 5000, 2.0)
    for s in ss:
        if s["side"] == "BUY":
            assert s["stop"] < s["entry"] < price + 0.3 * a
            assert all(t > s["entry"] for t in s["targets"])
        else:
            assert s["stop"] > s["entry"]
            assert all(t < s["entry"] for t in s["targets"])
        assert s["risk_aud"] <= 5000 * 0.02 + 1
    text = brief.render(h1.index[-1], price, st, lt, 3000.0, sup, res, a, ss, 5000, 2.0)
    assert "Gold brief" in text and "Support" in text


def test_brief_size_rounds_to_units():
    from goldbot import brief
    oz, risk = brief.size(20.0, 3600, 0.66, 5758, 2.0)
    assert abs(oz / 0.15 - round(oz / 0.15)) < 1e-9
    assert risk <= 5758 * 0.02 + 1


def _m15(rows, end="2026-12-04 05:00"):
    idx = pd.date_range(end=end, periods=len(rows), freq="15min", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def test_brief_needs_rejection_candle_and_respects_fast_falls():
    from goldbot import brief
    a = 20.0
    # eight red bars straight through 3,702: at the level, but nothing confirmed
    fall = _m15([(3750 - 6 * i, 3751 - 6 * i, 3743 - 6 * i, 3744 - 6 * i) for i in range(9)])
    mom, move = brief.momentum(fall, a)
    assert mom == "down" and move < -30
    assert not brief.rejection(fall, 3702.0, "BUY", a)
    sup, res = [(3702.0, 2), (3680.0, 2)], [(3752.0, 2), (3778.0, 2)]
    s = brief.setups(3703.0, sup, res, a, "mixed", 0.66, 5591, 2.0, fall, mom)[0]
    assert s["side"] == "BUY" and s["status"] != "LIVE NOW" and "NOT CONFIRMED" in s["status"]
    assert s["knife"] and s["half"]                      # buying a fast fall is half size
    full = brief.setups(3703.0, sup, res, a, "mixed", 0.66, 5591, 2.0, fall, None)[0]
    assert s["oz"] < full["oz"]

    # same fall, then a bar that dips to the level and closes green near its high
    bounce = pd.concat([fall, _m15([(3701, 3709, 3699, 3708)], end="2026-12-04 05:15")])
    assert brief.rejection(bounce, 3702.0, "BUY", a)
    s2 = brief.setups(3706.0, sup, res, a, "mixed", 0.66, 5591, 2.0, bounce, "down")[0]
    assert s2["status"] == "LIVE NOW"
    # ... but not if the next bar undercuts that low
    failed = pd.concat([bounce, _m15([(3708, 3708, 3695, 3696)], end="2026-12-04 05:30")])
    assert not brief.rejection(failed, 3702.0, "BUY", a)

    # mirror: a red rejection at resistance confirms a sell
    top = _m15([(3770, 3777, 3769, 3775), (3775, 3779, 3768, 3769)])
    assert brief.rejection(top, 3778.0, "SELL", a) and not brief.rejection(top, 3778.0, "BUY", a)


def test_brief_blocks_tight_ranges_and_news():
    from datetime import datetime, timezone
    from goldbot import brief
    a = 21.0
    ok = _m15([(3637, 3642, 3634, 3641)] * 3)
    sup, res = [(3636.0, 4), (3618.0, 2)], [(3647.0, 3), (3666.0, 3), (3680.0, 3)]
    ss = brief.setups(3638.0, sup, res, a, "mixed", 0.66, 5591, 2.0, ok, None)
    assert all(s["status"] != "LIVE NOW" for s in ss) and "tight range" in ss[0]["status"]
    wide = [(3700.0, 3), (3720.0, 3)]
    assert brief.setups(3638.0, sup, wide, a, "mixed", 0.66, 5591, 2.0, ok, None)[0]["status"] == "LIVE NOW"
    assert "news" in brief.setups(3638.0, sup, wide, a, "mixed", 0.66, 5591, 2.0, ok, None, True)[0]["status"]

    utc = timezone.utc
    # first Friday of Dec 2026 is the 4th; 08:30 New York = 13:30 UTC in winter
    blocked, line = brief.news_risk(datetime(2026, 12, 4, 11, 0, tzinfo=utc))
    assert blocked and "US jobs report" in line and "13:30" in line
    blocked, line = brief.news_risk(datetime(2026, 12, 4, 2, 0, tzinfo=utc))
    assert not blocked and "Heads up" in line
    assert brief.news_risk(datetime(2026, 12, 4, 15, 0, tzinfo=utc)) == (False, None)
    # summer time: 08:30 New York = 12:30 UTC
    assert "12:30" in brief.news_risk(datetime(2026, 7, 3, 11, 0, tzinfo=utc))[1]
    ev = [{"time": "2026-12-09T19:00:00Z", "name": "US Fed rate decision"}]
    assert brief.news_risk(datetime(2026, 12, 9, 17, 0, tzinfo=utc), ev)[0]


def test_brief_trend_turns_mixed_when_price_loses_fast_average():
    from goldbot import brief
    idx = pd.date_range("2026-11-20", periods=200, freq="h", tz="UTC")
    up = np.linspace(3500, 3750, 190)
    c = np.concatenate([up, up[-1] - np.arange(1, 11) * 3.0])      # 10 hours sliding lower
    h1 = pd.DataFrame({"open": c, "high": c + 3, "low": c - 3, "close": c}, index=idx)
    d = pd.DataFrame({"close": np.linspace(3400, 3700, 60)})
    assert brief.trend(h1.iloc[:190], d)[0] == "up"
    assert brief.trend(h1, d)[0] == "mixed"


class PaperBroker:
    env = "practice"

    def __init__(self, mid=3706.0, closed=()):
        self.px, self.open, self.closed, self.calls = mid, [], list(closed), []

    def bot_trades(self, tag): return [t for t in self.open if t["clientExtensions"]["tag"] == tag]
    def closed_trades(self, tag): return self.closed
    def trade(self, tid): return next(t for t in self.closed if t["id"] == tid)
    def mid(self, _): return self.px
    def instrument(self): return {"tradeUnitsPrecision": 0, "minimumTradeSize": "1"}
    def set_stop(self, tid, price): self.calls.append(("stop", tid, price))
    def close(self, tid): self.calls.append(("close", tid))

    def market(self, units, dist, tag, comment, take_profit):
        self.open.append({"id": "7", "price": str(self.px), "currentUnits": str(units),
                          "initialUnits": str(units), "clientExtensions": {"tag": tag, "comment": comment},
                          "stopLossOrder": {"price": str(self.px - dist * (1 if units > 0 else -1))}})
        self.calls.append(("open", units, round(dist, 2), take_profit))
        return {"price": str(self.px), "tradeOpened": {"tradeID": "7"}}


def test_paper_trader_follows_the_brief_rules():
    from datetime import datetime, timezone
    from goldbot import paper
    now = datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)
    sent = []
    send = lambda title, *a: sent.append(title)
    buy = dict(side="BUY", status="LIVE NOW", ok=True, entry=3704.0, stop=3689.0,
               targets=[3752.0, 3778.0], oz=4.8)
    wait = dict(buy, side="SELL", status="near")

    b = PaperBroker()
    assert paper.run(b, [dict(buy, status="at level, NOT CONFIRMED")], 20, False, send, now)[0] == "no confirmed setup"
    assert paper.run(b, [buy, wait], 20, True, send, now)[0].startswith("news block")
    log, st = paper.run(b, [buy, wait], 20, False, send, now)
    assert log == "opened" and st["open"] == ["7"]
    kind, units, dist, tp = b.calls[-1]
    assert kind == "open" and units == 4 and dist == 17.0 and tp == 3752.0   # 4.8oz*15/17, whole oz
    assert sent[-1] == "AUTO PAPER: BUY opened"

    assert paper.run(b, [buy], 20, False, send, now, st)[0] == "holding"     # one trade at a time
    b.px = 3724.0                                                            # +18, more than 1R
    assert paper.run(b, [buy], 20, False, send, now, st)[0].startswith("stop moved to entry")
    assert b.calls[-1] == ("stop", "7", 3706.0)
    assert paper.run(b, [buy], 20, True, send, now, st)[0] == "closed before news"

    # stopped out between runs: reported once, and no more trades that Sydney day
    lost = dict(b.open[0], realizedPL="-110.0", averageClosePrice="3689.0",
                closeTime="2026-12-07T02:10:00.000000000Z")
    b2 = PaperBroker(closed=[lost])
    log, st2 = paper.run(b2, [buy], 20, False, send, now, {"open": ["7"]})
    assert sent[-1] == "AUTO PAPER: EXIT BUY loss" and log.startswith("one loss today") and not b2.calls
    assert paper.run(b2, [buy], 20, False, send, datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc), st2)[0] == "opened"

    b3 = PaperBroker(mid=3730.0)                                             # ran away from the entry
    assert "skipped" in paper.run(b3, [buy], 20, False, send, now)[0]
    b3.env = "live"
    with pytest.raises(RuntimeError):
        paper.run(b3, [buy], 20, False, send, now)


def test_brief_rules_from_the_replay():
    """Dec 2026 replay: wider stop, sells are watch-only, half size with the daily trend."""
    from datetime import datetime, timezone
    from goldbot import brief, paper
    a, sup, res = 15.0, [(3650.0, 3), (3600.0, 2)], [(3700.0, 3), (3760.0, 1)]
    buy, sell = brief.setups(3655.0, sup, res, a, "mixed", 0.66, 5591, 2.0, lt="down")
    assert buy["trade"] and not sell["trade"]
    assert abs(buy["zone"] - buy["stop"]) == 18.0 and abs(sell["stop"] - sell["zone"]) == 18.0
    assert not buy["half"] and sell["half"]                       # sell is with the daily trend
    assert brief.setups(3655.0, sup, res, a, "mixed", 0.66, 5591, 2.0, lt="up")[0]["half"]
    text = brief.render(datetime(2026, 12, 21, tzinfo=timezone.utc), 3655.0, "mixed", "down", 3700.0,
                        sup, res, a, [buy, sell], 5591, 2.0)
    assert "SELL level 3,700: watch only" in text and "Paper test only" in text
    live_sell = dict(sell, status="LIVE NOW", ok=True)
    assert paper.run(PaperBroker(), [live_sell], a, False, lambda *x: None,
                     datetime(2026, 12, 21, 3, 0, tzinfo=timezone.utc))[0] == "no confirmed setup"
