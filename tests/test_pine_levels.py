from src.logic.pine_levels import apply_pine_levels, pine_long_plan

DW = {"close": "100", "Long Stop Loss": "95", "Long Target": "112", "Long Entry Zone Bot": "97", "Long Entry Zone Top": "99"}


def test_pine_levels_overwrite_llm_and_keep_higher_t2():
    wd = {"side": "LONG", "shares_plan": {"entry_zone_low": 99.5, "entry_zone_high": 100, "tactical_stop": 98.8,
                                         "target_1": 104, "target_2": 120}, "invalidation": {"price_level": 98.8}}
    assert apply_pine_levels(wd, DW) == "pine"
    sp = wd["shares_plan"]
    assert (sp["entry_zone_low"], sp["entry_zone_high"], sp["tactical_stop"], sp["target_1"], sp["target_2"]) == (97, 99, 95, 112, 120)
    assert wd["invalidation"]["price_level"] == 95 and wd["llm_levels"]["tactical_stop"] == 98.8


def test_invalid_pine_plan_keeps_llm_levels():
    bad = {**DW, "Long Target": "50"}
    assert pine_long_plan(bad) is None
    wd = {"side": "LONG", "shares_plan": {"tactical_stop": 74.5}}
    assert apply_pine_levels(wd, bad) == "llm" and wd["shares_plan"]["tactical_stop"] == 74.5


def test_no_pine_zone_drops_llm_zone_below_pine_stop():
    dw = {k: v for k, v in DW.items() if "Zone" not in k}
    wd = {"side": "LONG", "shares_plan": {"entry_zone_low": 94, "entry_zone_high": 96, "entry_type": "LIMIT", "target_2": 105}}
    apply_pine_levels(wd, dw)
    assert wd["shares_plan"]["entry_type"] == "NO_ENTRY" and wd["shares_plan"]["target_2"] == 0.0


def test_forming_bar_uses_previous_closed_bar_and_records_date():
    from src.logic.pine_levels import apply_pine_short_levels, pine_short_plan

    prev_closed = {
        "time": "2026-12-23", "close": "100",
        "Long Entry Zone Bot": "96", "Long Entry Zone Top": "98",
        "Long Stop Loss": "94", "Long Target": "110",
        "Short Entry Zone Bot": "102", "Short Entry Zone Top": "104",
        "Short Stop Loss": "106", "Short Target": "90",
    }
    today_forming = {
        "bar_date": "2026-12-24", "close": "101",
        "Long Entry Zone Bot": "99", "Long Entry Zone Top": "100.5",
        "Long Stop Loss": "98", "Long Target": "108",
        "long_stop_loss": "98", "long_target": "108",
        "Short Entry Zone Bot": "101.5", "Short Entry Zone Top": "103",
        "Short Stop Loss": "105", "Short Target": "93",
    }
    bars = [prev_closed, {**today_forming, "time": "2026-12-24"}]

    # Forming bar uses previous closed bar (2026-12-23), not today's bar
    p_form = pine_long_plan(today_forming, bars=bars, forming=True)
    assert p_form == {"close": 100.0, "stop": 94.0, "target": 110.0, "zone_low": 96.0, "zone_high": 98.0}
    wd_form = {"side": "LONG", "shares_plan": {}}
    assert apply_pine_levels(wd_form, today_forming, bars=bars, forming=True) == "pine"
    assert wd_form["levels_bar_date"] == "2026-12-23"
    assert wd_form["shares_plan"]["target_1"] == 110.0 and wd_form["shares_plan"]["tactical_stop"] == 94.0

    # Short side forming bar also uses previous closed bar
    ps_form = pine_short_plan(today_forming, bars=bars, forming=True)
    assert ps_form == {"close": 100.0, "stop": 106.0, "target": 90.0, "zone_low": 102.0, "zone_high": 104.0}
    wd_short = {"side": "SHORT", "shares_plan": {}}
    assert apply_pine_short_levels(wd_short, today_forming, bars=bars, forming=True) == "pine"
    assert wd_short["levels_bar_date"] == "2026-12-23"
    assert wd_short["shares_plan"]["tactical_stop"] == 106.0 and wd_short["shares_plan"]["target_1"] == 90.0

    # Closed bar (forming=False) uses its own levels and own date
    wd_closed = {"side": "LONG", "shares_plan": {}}
    assert apply_pine_levels(wd_closed, today_forming, bars=bars, forming=False) == "pine"
    assert wd_closed["levels_bar_date"] == "2026-12-24"
    assert wd_closed["shares_plan"]["target_1"] == 108.0 and wd_closed["shares_plan"]["tactical_stop"] == 98.0

    # Validates against the closed bar's own close (invalid closed bar returns None even if forming bar looks valid)
    bad_closed = {**prev_closed, "Long Stop Loss": "101"}  # 101 > closed bar close 100
    assert pine_long_plan(today_forming, bars=[bad_closed, {**today_forming, "time": "2026-12-24"}], forming=True) is None
