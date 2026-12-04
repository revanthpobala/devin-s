/*
 * Decision-summary filter tests for the Radar page.
 *
 * Run: node tests/radar_decision_filter.test.js
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = path.resolve(__dirname, '..');
const SRC = fs.readFileSync(path.join(ROOT, 'web', 'static', 'js', 'watchlist.js'), 'utf8');
const HTML = fs.readFileSync(path.join(ROOT, 'web', 'radar.html'), 'utf8');
const WL_HTML = fs.readFileSync(path.join(ROOT, 'web', 'watchlist.html'), 'utf8');

let passed = 0;
let failed = 0;

function test(name, fn) {
  try {
    fn();
    passed++;
    console.log(`  ok    ${name}`);
  } catch (e) {
    failed++;
    console.log(`  FAIL  ${name}\n          ${e.message}`);
  }
}

const win = {
  addEventListener() {},
  removeEventListener() {},
  location: {},
  AppState: { currentArchiveDate: null },
  AppApi: {
    getWatchTargets: async () => ({ targets: [] }),
    getSuggestedTrades: async () => ({ trades: [] }),
  },
};
const ctx = {
  window: win,
  document: {
    getElementById: () => null,
    querySelectorAll: () => [],
    documentElement: { getAttribute: () => 'light' },
    addEventListener() {},
  },
  console,
  setTimeout,
  clearTimeout,
  localStorage: { getItem: () => null, setItem() {} },
};
ctx.window.window = win;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(SRC, ctx);

const W = win.AppWatchlist;

test('decision categories match the live research verdicts', () => {
  assert.strictEqual(W._radarDecisionKey({ verdict: 'ENTER (Limit @ Floor)' }), 'ENTER');
  assert.strictEqual(W._radarDecisionKey({ verdict: 'ARMED' }), 'ARMED');
  assert.strictEqual(W._radarDecisionKey({ verdict: 'STALK' }), 'STALK');
  assert.strictEqual(W._radarDecisionKey({ verdict: 'WATCH (EVENT RISK)' }), 'WATCH');
  assert.strictEqual(W._radarDecisionKey({ verdict: 'HOLD' }), 'HOLD');
  assert.strictEqual(W._radarDecisionKey({ verdict: 'TRIM' }), 'TRIM');
  assert.strictEqual(W._radarDecisionKey({ verdict: 'CASH_SKIP' }), 'SKIP');
  assert.strictEqual(W._radarDecisionKey({ verdict: 'SKIP' }), 'SKIP');
  assert.strictEqual(W._radarDecisionKey({ verdict: '' }), 'OTHER');
});

test('parsed judge verdict is used when the row verdict is absent', () => {
  assert.strictEqual(W._radarDecisionKey({ parsed_json: { judge_verdict: 'ARMED' } }), 'ARMED');
});

test('action labels map to BUY ON PULLBACK / BUY NOW / WAIT / AVOID etc', () => {
  assert.strictEqual(W._actionKey({ decision_label: 'BUY ON PULLBACK' }), 'BUY_ON_PULLBACK');
  assert.strictEqual(W._actionKey({ decision_label: 'BUY NOW' }), 'BUY_NOW');
  assert.strictEqual(W._actionKey({ decision_label: 'WAIT FOR CONFIRMATION' }), 'WAIT');
  assert.strictEqual(W._actionKey({ decision_label: 'AVOID' }), 'AVOID');
  assert.strictEqual(W._actionKey({ decision_label: 'HOLD (plan rejected)' }), 'HOLD');
  assert.strictEqual(W._actionKey({ decision_label: 'SELL ON RALLY' }), 'SELL_ON_RALLY');
  assert.strictEqual(W._actionKey({}), 'NONE');
});

test('radar page exposes the decision filter and a table decision column', () => {
  assert.ok(HTML.includes('id="radar-decision-chips"'), 'missing decision chip container');
  assert.ok(HTML.includes('Decision Summary:'), 'missing decision filter label');
  assert.ok(SRC.includes('>Decision</th>'), 'missing Decision table column');
  assert.ok(SRC.includes('_radarDecisionKey'), 'missing decision classifier');
});

test('watchlist page exposes the same decision filter and column', () => {
  assert.ok(WL_HTML.includes('id="watchlist-decision-chips"'), 'missing watchlist decision chips');
  assert.ok(WL_HTML.includes('id="watchlist-action-chips"'), 'missing watchlist action chips');
  assert.ok(SRC.includes('VERDICT / LANE'), 'missing watchlist verdict/lane column');
  assert.ok(SRC.includes('>ACTION</th>'), 'missing watchlist action column');
  assert.ok(SRC.includes('updateDecisionChips'), 'missing watchlist chip updater');
  assert.ok(SRC.includes('_actionKey'), 'missing action classifier');
  assert.ok(SRC.includes('_decisionFilter'), 'missing watchlist decision filter state');
});

test('selecting BUY_ON_PULLBACK shows all matching targets instead of clamping to default ACTIONABLE tab', () => {
  W._activeFilter = 'ACTIONABLE';
  W._decisionFilter = 'ALL';
  W._actionFilter = 'ALL';
  W._searchQuery = '';
  W._allTargets = [
    { ticker: 'DRI', date: '2026-11-30', status: 'STALKING', verdict: 'STALK', decision_label: 'BUY ON PULLBACK', distance_to_entry_pct: 1.37, action: { label: 'WAIT' }, thesis: ['Pullback to 20d EMA'] },
    { ticker: 'HOOD', date: '2026-11-28', status: 'STALKING', verdict: 'STALK', decision_label: 'BUY ON PULLBACK', distance_to_entry_pct: 6.56, action: { label: 'WAIT' }, thesis: ['Wait for deeper base retest'] },
    { ticker: 'CAT', date: '2026-11-29', status: 'STALKING', verdict: 'STALK', decision_label: 'BUY ON PULLBACK', distance_to_entry_pct: 6.09, action: { label: 'WAIT' }, thesis: ['Industrial leader coil'] },
    { ticker: 'AVGO', date: '2026-11-30', status: 'STALKING', verdict: 'SKIP', decision_label: 'AVOID', distance_to_entry_pct: 0.4, action: { label: 'ACT' }, thesis: ['Skip chasing'] },
  ];
  assert.strictEqual(W.getFilteredTargets().length, 2);
  W.setActionFilter('BUY_ON_PULLBACK');
  assert.strictEqual(W._activeFilter, 'ALL');
  assert.strictEqual(W.getFilteredTargets().length, 3);
});

test('search handles array thesis without crashing and searches full watchlist across active tabs', () => {
  W._activeFilter = 'ACTIONABLE';
  W._actionFilter = 'ALL';
  W._decisionFilter = 'ALL';
  W._allTargets = [
    { ticker: 'DRI', date: '2026-11-30', status: 'STALKING', verdict: 'STALK', decision_label: 'BUY ON PULLBACK', entry_zone_high: 240.01, distance_to_entry_pct: 1.37, action: { label: 'WAIT' }, thesis: ['Restaurant margin expansion', 'Support at 240'] },
    { ticker: 'CAT', date: '2026-11-29', status: 'STALKING', verdict: 'STALK', decision_label: 'BUY ON PULLBACK', entry_zone_high: 385.5, distance_to_entry_pct: 6.09, action: { label: 'WAIT' }, thesis: ['Infrastructure backlog', 'Wait for 50d SMA'] },
  ];
  W.setSearchQuery('$cat');
  assert.deepStrictEqual(Array.from(W.getFilteredTargets(), t => t.ticker), ['CAT']);
  W.setSearchQuery('backlog');
  assert.deepStrictEqual(Array.from(W.getFilteredTargets(), t => t.ticker), ['CAT']);
  W.setSearchQuery('240.01');
  assert.deepStrictEqual(Array.from(W.getFilteredTargets(), t => t.ticker), ['DRI']);
  W.setSearchQuery('buy on pullback');
  assert.strictEqual(W.getFilteredTargets().length, 2);
  W.setSearchQuery('');
  assert.deepStrictEqual(Array.from(W.getFilteredTargets(), t => t.ticker), ['DRI']);
});

test('clicking All chip from ACTIONABLE shows full watchlist and null numeric sort never produces NaN', () => {
  W._activeFilter = 'ACTIONABLE';
  W._actionFilter = 'ALL';
  W._decisionFilter = 'ALL';
  W._searchQuery = '';
  W._allTargets = [
    { ticker: 'A', date: '2026-11-30', status: 'STALKING', r_multiple: null, distance_to_entry_pct: 5.0 },
    { ticker: 'B', date: '2026-11-30', status: 'IN_ZONE', r_multiple: 1.5, distance_to_entry_pct: 0.0 },
    { ticker: 'C', date: '2026-11-30', status: 'STALKING', r_multiple: null, distance_to_entry_pct: 8.0 },
    { ticker: 'D', date: '2026-11-30', status: 'IN_TRADE', r_multiple: -0.5, distance_to_entry_pct: 2.0 },
  ];
  assert.strictEqual(W.getFilteredTargets().length, 2);
  W.setActionFilter('ALL');
  assert.strictEqual(W.getFilteredTargets().length, 4);
  W.setSort('r_multiple');
  assert.deepStrictEqual(Array.from(W.getFilteredTargets(), t => t.ticker).slice(0, 2), ['D', 'B']);
  W.setSort('r_multiple');
  assert.deepStrictEqual(Array.from(W.getFilteredTargets(), t => t.ticker).slice(0, 2), ['B', 'D']);
});

test('broker-held swing row uses simulated paper_fill/entryMid instead of broker_avg_price in P&L cell', () => {
  const rowHtml = W.renderTargetRow({
    ticker: 'GOOGL',
    date: '2026-11-30',
    status: 'IN_TRADE',
    side: 'LONG',
    last_price: 205.0,
    entry_zone_low: 198.0,
    entry_zone_high: 202.0,
    entry_midpoint: 200.0,
    paper_fill: 200.0,
    fill_price: 115.0,
    broker_held: true,
    broker_avg_price: 115.0,
    broker_qty: 300,
    tactical_stop: 190.0,
    target_1: 220.0,
    r_multiple: 0.5,
    trade_dollar_pnl: 500,
    is_paper_open: true,
    is_manage_holding: false,
  });
  assert.ok(rowHtml.includes('+$5.00/sh'), `expected simulated +$5.00/sh vs $200 paper_fill, got: ${rowHtml}`);
  assert.ok(!rowHtml.includes('+$90.00/sh'), 'must not leak $115 Schwab basis into simulated swing P&L');
});

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
