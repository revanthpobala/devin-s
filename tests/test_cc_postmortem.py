from src.tracking import cc_postmortem as cc


def _order(oid, inst, sym, px, qty, day):
    return {"orderId": oid, "status": "FILLED", "closeTime": f"{day}T15:00:00+0000",
            "orderLegCollection": [{"legId": 1, "instruction": inst, "quantity": qty,
                                    "instrument": {"assetType": "OPTION", "symbol": sym, "underlyingSymbol": "AMZN"}}],
            "orderActivityCollection": [{"executionLegs": [{"legId": 1, "price": px, "quantity": qty, "time": f"{day}T15:00:00+0000"}]}]}


SYM = "AMZN  261016C00270000"


def test_parse_and_fifo_buyback_then_expiry():
    p = cc.parse_orders([_order(1, "SELL_TO_OPEN", SYM, 3.0, 2, "2026-10-01"),
                         _order(2, "BUY_TO_CLOSE", SYM, 1.0, 1, "2026-10-08"),
                         {"orderId": 3, "status": "CANCELED"}])
    assert p["opens"][0]["strike"] == 270.0 and p["opens"][0]["expiry"] == "2026-10-16" and len(p["closes"]) == 1
    lots = [{**p["opens"][0], "open_date": "2026-10-01", "premium": 3.0}]
    cc.allocate_closes(lots, p["closes"])
    assert lots[0]["btc_qty"] == 1 and lots[0]["btc_cost"] == 1.0
    assert cc.settle_lot(lots[0], None, "2026-10-10") is None
    away = cc.settle_lot(lots[0], 280.0, "2026-10-17")
    assert away == {"outcome": "CALLED_AWAY", "leg_pnl": 3.0 - (1.0 + 10.0 * 1) / 2}
    assert cc.settle_lot(lots[0], 260.0, "2026-10-17")["outcome"] == "EXPIRED_OTM"


def test_full_buyback_settles_immediately():
    lot = {"qty": 1, "btc_qty": 1, "btc_cost": 1.5, "premium": 3.0, "strike": 270.0, "expiry": "2026-12-18"}
    assert cc.settle_lot(lot, None, "2026-10-10") == {"outcome": "BOUGHT_BACK", "leg_pnl": 1.5}


def test_parse_orders_excludes_multileg_spreads_and_cash_indices():
    spread = {
        "orderId": 10,
        "status": "FILLED",
        "closeTime": "2026-10-15T15:00:00+0000",
        "orderLegCollection": [
            {"legId": 1, "instruction": "BUY_TO_OPEN", "quantity": 1,
             "instrument": {"assetType": "OPTION", "symbol": "AMZN  261016C00265000", "underlyingSymbol": "AMZN"}},
            {"legId": 2, "instruction": "SELL_TO_OPEN", "quantity": 1,
             "instrument": {"assetType": "OPTION", "symbol": "AMZN  261016C00270000", "underlyingSymbol": "AMZN"}},
        ],
        "orderActivityCollection": [],
    }
    ndx_short = {
        "orderId": 11,
        "status": "FILLED",
        "closeTime": "2026-10-15T15:00:00+0000",
        "orderLegCollection": [
            {"legId": 1, "instruction": "SELL_TO_OPEN", "quantity": 1,
             "instrument": {"assetType": "OPTION", "symbol": "NDXP  261015C29325000", "underlyingSymbol": "NDXP"}},
        ],
        "orderActivityCollection": [{"executionLegs": [{"legId": 1, "price": 628.92, "quantity": 1, "time": "2026-10-15T15:00:00+0000"}]}],
    }
    res = cc.parse_orders([spread, ndx_short, _order(12, "SELL_TO_OPEN", SYM, 1.10, 1, "2026-11-10")])
    assert len(res["opens"]) == 1 and res["opens"][0]["underlying"] == "AMZN"

    # A 2-leg covered-call roll (BUY_TO_CLOSE old strike + SELL_TO_OPEN new strike, zero BUY_TO_OPEN) MUST be kept
    cc_roll = {
        "orderId": 13,
        "status": "FILLED",
        "closeTime": "2026-11-14T15:00:00+0000",
        "orderLegCollection": [
            {"legId": 1, "instruction": "BUY_TO_CLOSE", "quantity": 1,
             "instrument": {"assetType": "OPTION", "symbol": "AMZN  261120C00280000", "underlyingSymbol": "AMZN"}},
            {"legId": 2, "instruction": "SELL_TO_OPEN", "quantity": 1,
             "instrument": {"assetType": "OPTION", "symbol": "AMZN  261218C00295000", "underlyingSymbol": "AMZN"}},
        ],
        "orderActivityCollection": [
            {"executionLegs": [
                {"legId": 1, "price": 2.40, "quantity": 1, "time": "2026-11-14T15:00:00+0000"},
                {"legId": 2, "price": 3.10, "quantity": 1, "time": "2026-11-14T15:00:00+0000"},
            ]}
        ],
    }
    roll_parsed = cc.parse_orders([cc_roll])
    assert len(roll_parsed["closes"]) == 1 and roll_parsed["closes"][0]["px"] == 2.40
    assert len(roll_parsed["opens"]) == 1 and roll_parsed["opens"][0]["strike"] == 295.0


