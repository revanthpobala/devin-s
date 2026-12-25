from src.logic.layered_entry import build_layers
from src.tracking import research_scorecard as rs


def b(d, o, h, l, c):
    return {"date": d, "open": o, "high": h, "low": l, "close": c}


def test_market_limit_layer_on_a_runaway():
    """Spot 53.82 above zone 52.40-53.37: the limit never fills, market and layers catch the run to T1."""
    after = [b("2026-10-27", 54.0, 55.0, 53.6, 54.8), b("2026-10-28", 55.0, 60.0, 54.9, 59.5),
             b("2026-10-29", 59.6, 63.5, 59.0, 63.0)]
    stop, t1 = 51.04, 63.12
    assert rs.score_market(after, stop, t1) == rs._net(54.0, t1, stop)
    assert rs.score_limit(after, 53.37, stop, t1) is None
    lay = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500)
    res = rs.score_layers(after, lay)
    assert res["fills"] == 1                     # starter only (cap 54.07 >= open 54.0)
    starter = lay["tranches"][0]
    full = sum(t["shares"] * (t["price"] - stop) for t in lay["tranches"])
    assert abs(res["r"] - starter["shares"] * (t1 * (1 - rs.FEE) - 54.0 * (1 + rs.FEE)) / full) < 1e-9


def test_stop_first_on_a_shared_bar_and_limit_fill():
    after = [b("2026-10-27", 54.0, 54.2, 53.0, 53.2), b("2026-10-28", 53.1, 70.0, 50.0, 52.0)]
    assert rs.score_limit(after, 53.37, 51.04, 63.12) == rs._net(53.37, 51.04, 51.04)   # stop and T1 same bar
    assert rs.score_market(after, 51.04, 63.12) == rs._net(54.0, 51.04, 51.04)
    assert rs._net(54.0, 51.04, 51.04) < -1.0  # -1R plus round-trip friction (rs.FEE > 0)


def test_gap_through_stop_exits_at_the_open():
    after = [b("2026-10-27", 54.0, 54.5, 53.5, 54.2), b("2026-10-28", 49.0, 50.0, 48.0, 49.5)]
    assert rs.score_market(after, 51.04, 63.12) == rs._net(54.0, 49.0, 51.04)
    lay = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500)
    res = rs.score_layers(after, lay)
    full = sum(t["shares"] * (t["price"] - 51.04) for t in lay["tranches"])
    sh = lay["tranches"][0]["shares"]
    assert res["fills"] == 1 and abs(res["r"] - sh * (49.0 * (1 - rs.FEE) - 54.0 * (1 + rs.FEE)) / full) < 1e-9


def test_unfilled_layers_cancel_when_plan_ends():
    lay = build_layers(107.54, 105.80, 106.99, 104.50, 110.20, atr=2.9, risk_budget_usd=500)  # limits only
    after = [b("2026-10-08", 108.0, 111.0, 107.5, 110.5)]           # T1 prints, nothing filled
    assert rs.score_layers(after, lay) == {"r": None, "fills": 0}


def test_score_row_buckets_and_spot_guard():
    bars = [b(f"2026-10-{d:02d}", 100, 101, 99, 100 + d * 0.0) for d in range(1, 15)]
    bars[-1] = b("2026-10-14", 110, 111, 109, 110.0)                  # +10% into the research day
    bars += [b(f"2026-10-{d:02d}", 110, 112, 109, 111.0) for d in range(15, 25)]
    spy = {x["date"]: 500.0 for x in bars}
    row = {"date": "2026-10-14", "spot_at_signal": 4725.0, "entry_low": 105, "entry_high": 107,
           "stop": 103, "target_1": 125, "atr_at_signal": 2.0}              # R:R at market (125-110)/7 = 2.14
    out = rs.score_row(row, bars, spy, sorted(spy))
    assert out["spot"] == 110.0                                       # bad stored spot replaced by the bar
    assert out["run_bucket"] == "RAN" and round(out["rel10_pre"], 3) == 0.1
    assert round(out["h5"], 4) == round(111 / 110 - 1, 4) and out["s5"] == 0.0
    assert out["limit_filled"] == 0 and out["layer_mode"] == "STARTER_PLUS_LIMITS"
    assert out["r_b2_2atr"] is not None and out["r_c2_2close"] is not None
    assert out["spy_above_ema20"] is None  # fewer than 20 SPY bars in this synthetic fixture


def test_catastrophic_gap_open_and_two_close_shadow_stop():
    # Gap down below cat_long on day 2 must exit at the actual open (85.0), not cat_long (94.0).
    bars_gap = [b("2026-10-01", 100.0, 101.0, 99.0, 100.0), b("2026-10-02", 85.0, 88.0, 84.0, 86.0)]
    assert rs._walk(bars_gap, 0, 100.0, 96.0, 112.0, close_only=True, catastrophic_r=1.5) == rs._net(100.0, 85.0, 96.0)
    lay = build_layers(100.0, 98.0, 100.0, 96.0, 112.0, atr=2.0, risk_budget_usd=500.0)
    res_l = rs.score_layers(bars_gap, lay, close_only=True, catastrophic_r=1.5)
    assert res_l["fills"] >= 1 and res_l["r"] < -1.5

    # confirm_closes=2 survives a 1-day dip below stop that recovers on day 2 and hits T1 on day 3.
    bars_shake = [
        b("2026-10-01", 100.0, 100.5, 95.0, 95.5),  # 1st close < 96 stop (survives; low 95 > cat 92)
        b("2026-10-02", 96.0, 101.0, 95.8, 100.5),  # recovers -> streak resets
        b("2026-10-03", 101.0, 113.0, 100.5, 112.0),  # hits T1 112
    ]
    assert rs._walk(bars_shake, 0, 100.0, 96.0, 112.0, close_only=True, catastrophic_r=2.0, confirm_closes=2) == rs._net(100.0, 112.0, 96.0)

    # Two consecutive closes below stop must exit on the second close.
    bars_2c = [
        b("2026-10-01", 100.0, 100.5, 95.0, 95.5),
        b("2026-10-02", 95.5, 96.0, 94.0, 94.5),
        b("2026-10-03", 95.0, 113.0, 94.5, 112.0),
    ]
    assert rs._walk(bars_2c, 0, 100.0, 96.0, 112.0, close_only=True, catastrophic_r=2.0, confirm_closes=2) == rs._net(100.0, 94.5, 96.0)


def test_spy_above_ema20_helper():
    dates = [f"2026-10-{d:02d}" for d in range(1, 26)]
    up_spy = {d: 500.0 + i for i, d in enumerate(dates)}
    dn_spy = {d: 550.0 - i for i, d in enumerate(dates)}
    assert rs._spy_above_ema20(up_spy, dates, dates[-1]) == 1
    assert rs._spy_above_ema20(dn_spy, dates, dates[-1]) == 0
    assert rs._spy_above_ema20(up_spy, dates[:10], dates[9]) is None
