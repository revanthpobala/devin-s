"use strict";
// Cash-index gamma strip (SPX/NDX sidecar): renders flip/walls/stale from matrix.index_gex,
// shows honest unavailable shell for a missing symbol, and vanishes entirely on legacy matrices.
const assert = require("assert");
const { loadDesk } = require("./helpers/desk_dom_harness");

const h = loadDesk({});
const mkEtf = (spot) => ({ spot, change_pct_1d: 1, gex: { regime: "LONG_GAMMA", gamma_flip: 690, call_wall: 720, put_wall: 680 }, intraday_gex: {}, options_flow: null });
const flow = {
  master_regime: "EXPANSION_BULLISH", master_summary: "test", active_trades: [],
  etfs: { SPY: mkEtf(700), QQQ: mkEtf(600), IWM: mkEtf(220), SMH: mkEtf(250) },
  index_gex: {
    SPX: { symbol: "SPX", spot: 7399.22, change_pct_1d: 0.77, gex_stale: false,
           gex: { regime: "LONG_GAMMA", gamma_flip: 7397.06, call_wall: 7400, put_wall: 7000 },
           intraday_gex: { regime: "LONG_GAMMA", gamma_flip: 7337.08, call_wall: 7400, put_wall: 7340 } },
    NDX: { symbol: "NDX", spot: 26800, change_pct_1d: -0.45, gex_stale: true,
           gex: { regime: "SHORT_GAMMA", gamma_flip: 26700, call_wall: 27000, put_wall: 26500 },
           intraday_gex: { regime: "UNKNOWN" } },
  },
};

const html = h.AppDesk.renderEtfFlowTab(flow);
assert.ok(html.includes("CASH INDEX GAMMA"), "strip header missing");
assert.ok(html.includes("7399.22"), "SPX spot missing");
assert.ok(html.includes("+0.77%"), "SPX pct change missing");
assert.ok(html.includes("-0.45%"), "NDX pct change missing");
assert.ok(html.includes("STALE"), "NDX stale pill missing");
assert.ok(html.includes("SHORT_GAMMA"), "NDX regime missing");
assert.ok(!html.includes("chain unavailable"), "no unavailable shell when both present");

// Missing NDX record -> honest unavailable shell for that symbol only
const partial = JSON.parse(JSON.stringify(flow));
delete partial.index_gex.NDX;
const htmlPartial = h.AppDesk.renderEtfFlowTab(partial);
assert.ok(htmlPartial.includes("NDX"), "NDX label missing");
assert.ok(htmlPartial.includes("chain unavailable"), "missing symbol must render unavailable shell");

// Legacy matrix without index_gex -> no strip, no crash
delete flow.index_gex;
const htmlLegacy = h.AppDesk.renderEtfFlowTab(flow);
assert.ok(!htmlLegacy.includes("CASH INDEX GAMMA"), "strip must not render without index_gex");
console.log("cash index gex strip ok");
