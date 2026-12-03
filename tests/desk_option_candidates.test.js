"use strict";
// Option-structure candidates card: renders legs, per-contract $, R:R, breakevens, forward badge; hostile nulls never throw.
const assert = require("assert");
const { loadDesk } = require("./helpers/desk_dom_harness");

const h = loadDesk({});
const base = { symbol: "SPY", spot: 739.8, timing_gate: {}, intraday_plan: {}, condor_plan: {}, swing_plan: {}, swing_condor: {}, em: {} };

const none = h.AppDesk.renderIndexSetupBlock({ ...base }, false);
assert.ok(!none.includes("OPTION STRUCTURES"), "no card without candidates");

const idx = { ...base, option_candidates: [{
  structure: "PUT_BROKEN_WING_BUTTERFLY", expiry: "2026-12-07", kind: "DEBIT", net_debit: 0.51, max_profit: 5.49, max_loss: 6.51,
  reward_risk: 0.84, breakevens: [728.51, 739.49],
  legs: [{ side: "P", strike: 740, qty: 1, price: 3.88 }, { side: "P", strike: 734, qty: -2, price: 1.96 }, { side: "P", strike: 722, qty: 1, price: 0.55 }],
  measurement: { status: "UNMEASURED", n: 3 },
}] };
const html = h.AppDesk.renderIndexSetupBlock(idx, false);
assert.ok(html.includes("PUT BROKEN WING BUTTERFLY") && html.includes("2026-12-07"), "structure/expiry missing");
assert.ok(html.includes("+1×740P") && html.includes("−2×734P") && html.includes("+1×722P"), "legs missing");
assert.ok(html.includes("$51") && html.includes("$549") && html.includes("$651") && html.includes("0.84R"), "per-contract numbers missing");
assert.ok(html.includes("728.51 / 739.49") && html.includes("UNMEASURED n=3"), "breakevens/badge missing");

// Hostile payload: unbounded profit, null reward_risk, missing legs/measurement, markup in strings
const bad = { ...base, option_candidates: [{ structure: "X<script>", kind: "<b>", net_debit: null, max_profit: null, max_loss: null, reward_risk: null }] };
const htmlBad = h.AppDesk.renderIndexSetupBlock(bad, false);
assert.ok(!htmlBad.includes("<script>") && htmlBad.includes("∞") && htmlBad.includes("n/a"), "hostile candidate not escaped/handled");
console.log("option candidates card ok");

// Cash-index strip: a LOW_CONFIDENCE gamma sign renders as "LOW CONF (raw sign)" with reasons, never as a plain regime.
const mkEtf = (spot) => ({ spot, change_pct_1d: 1, gex: { regime: "LONG_GAMMA", gamma_flip: 690, call_wall: 720, put_wall: 680 }, intraday_gex: {}, options_flow: null });
const flow = {
  master_regime: "MIXED_GAMMA", master_summary: "t", active_trades: [],
  etfs: { SPY: mkEtf(700), QQQ: mkEtf(600), IWM: mkEtf(220), SMH: mkEtf(250) },
  index_gex: { SPX: { symbol: "SPX", spot: 7400, change_pct_1d: 0.1, gex_stale: false,
    gex: { regime: "LOW_CONFIDENCE", raw_regime: "SHORT_GAMMA", low_confidence: true, confidence_reasons: ["net is 2% of gross gamma (sign is a residual)"], gamma_flip: 7414 },
    intraday_gex: { regime: "LONG_GAMMA", low_confidence: false } } },
};
const f = h.AppDesk.renderEtfFlowTab(flow);
assert.ok(f.includes("LOW CONF (SHORT)") && f.includes("sign is a residual"), "low-confidence pill/tooltip missing");
console.log("low confidence pill ok");
