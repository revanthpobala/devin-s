/*
 * Truthfulness regression tests for the /options-flow page.
 *
 * Run: node tests/options_flow_page.test.js
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = path.resolve(__dirname, '..');
const DESK_SRC = fs.readFileSync(path.join(ROOT, 'web', 'static', 'js', 'desk.js'), 'utf8');
const PAGE_HTML = fs.readFileSync(path.join(ROOT, 'web', 'options_flow.html'), 'utf8');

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

function makeEl(id) {
  let _html = '';
  const el = {
    id,
    className: '',
    value: '',
    innerText: '',
    style: { cssText: '', display: '' },
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return _html; },
    set(v) { _html = String(v); },
  });
  return el;
}

function createHarness() {
  const els = {
    'standalone-options-flow-body': makeEl('standalone-options-flow-body'),
    'of-page-spot': makeEl('of-page-spot'),
    'of-page-spot-chg': makeEl('of-page-spot-chg'),
    'of-page-ticker': makeEl('of-page-ticker'),
    'of-page-custom-ticker': makeEl('of-page-custom-ticker'),
  };
  const doc = {
    getElementById: (id) => els[id] || null,
    createElement: () => makeEl('created'),
    querySelector: () => null,
    documentElement: { getAttribute: () => 'light' },
    addEventListener: () => {},
    body: { appendChild: () => {} },
  };
  const win = { AppState: { currentDesk: 'flow' }, AppApi: {} };
  const ctx = {
    window: win,
    document: doc,
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    getComputedStyle: () => ({ getPropertyValue: () => '460' }),
    fetch: async () => ({ ok: false }),
    AbortController,
    setTimeout,
    clearTimeout,
    console,
  };
  ctx.window.window = win;
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(DESK_SRC, ctx);
  return { AppDesk: win.AppDesk, els };
}

function sampleFlow() {
  return {
    ticker: 'SPY',
    status: 'ok',
    underlying_price: 734.89,
    net_percent_change: 0.42,
    as_of: '14:05:00',
    cached_at: '02:05:00 PM',
    days_out: 45,
    put_to_call: 0.72,
    total_call_premium: 90_000_000,
    total_put_premium: 30_000_000,
    total_call_volume: 500000,
    total_put_volume: 360000,
    flow_sentiment: 'Bullish',
    sentiment_label: 'Bullish Call Activity (P/C 0.72)',
    anomalies: [{
      time: '02:04:59 PM', expiry: '2026-11-30', strike: 733, c_p: 'Call', type: 'CALL',
      spot: 734.89, side: 'Ask', price: 4.2, b_s: 'BUY', order_type: 'Split', size: 200,
      premium: 98_900_000, dte: 0, volume: 235000, open_interest: 2240, vol_to_oi: 104.9,
      bid: 4.15, ask: 4.25, mid: 4.2, is_unusual_purple: true, is_whale_orange: true,
    }],
    ai_summary: { bullets: [] },
    zero_dte_setup: {
      verdict: 'TAKE_CALLS',
      verdict_label: 'CALL FLOW BIAS (UNMEASURED)',
      conviction: 4,
      measured: false,
      play: 'SPY 0DTE $733C reference',
      side: 'CALL',
      expiry: '0DTE',
      strike: 733,
      entry: '$734.89 (reference spot)',
      stop: '$730.23 (Gamma Flip reference · dealer sign assumed)',
      target1: '$737.00 (Call Wall reference)',
      time_box: 'Flat before 3:45 PM ET EOD',
      why: 'Descriptive tape read (unmeasured, 0-1 DTE GEX LONG_GAMMA): $98.9M cumulative session notional at the 733 strike (last print Ask; 104.9x session volume/OI). Reference only — not a trade signal.',
      kill_it_if: 'Spot 5m candle closes back below $730.23 (Gamma Flip reference) on volume. This invalidates the tape read; it is not a trade stop.',
    },
    verification: {
      flow_bias: { status: 'CONTEXT', badge: 'CONTEXT' },
      gex_walls: {
        status: 'CONTEXT', badge: 'CONTEXT',
        validation: {
          LONG_GAMMA: { n: 4683, wall_containment_pct: 48.4 },
          SHORT_GAMMA: { n: 1339, wall_containment_pct: 51.6 },
        },
      },
      zero_dte_card: { status: 'UNMEASURED', badge: 'FWD LOG · n=1/200', observations: 1, required: 200 },
      source: 'Schwab option chain + Tastytrade volatility',
      as_of_et: '14:05:00',
      chain_days: 45,
      scorecard_scored_at: '2026-11-27T20:50:40',
      oi_note: 'Open interest is prior-session; volume and premium are cumulative session totals',
      side_note: "Side is the last print's location vs the current quote, not the direction of the session's volume",
    },
  };
}

const { AppDesk, els } = createHarness();
const body = els['standalone-options-flow-body'];

test('unmeasured 0DTE card renders reference levels, never a trade ticket', () => {
  AppDesk._drawDedicatedOptionsFlow(sampleFlow(), body);
  const html = body.innerHTML;
  assert.ok(html.includes('NOT A TRADE · CONTEXT ONLY'), 'missing NOT A TRADE badge');
  assert.ok(html.includes('REFERENCE SPOT'), 'missing REFERENCE SPOT label');
  assert.ok(html.includes('INVALIDATION REF'), 'missing INVALIDATION REF label');
  assert.ok(html.includes('GAMMA WALL REF'), 'missing GAMMA WALL REF label');
  assert.ok(!html.includes('>ENTRY ZONE<'), 'must not render ENTRY ZONE for an unmeasured card');
  assert.ok(!html.includes('>STOP LOSS<'), 'must not render STOP LOSS for an unmeasured card');
  assert.ok(!html.includes('>TARGET 1<'), 'must not render TARGET 1 for an unmeasured card');
  assert.ok(!html.includes('Conviction:'), 'must not render conviction for an unmeasured card');
  assert.ok(html.includes('Forward-logged · 1/200 · not yet measured'), 'missing forward-log progress');
  assert.ok(html.includes('as of 14:05:00 ET'), 'missing as-of timestamp');
  assert.ok(html.includes('INVALIDATION IF'), 'missing INVALIDATION IF wording');
  assert.ok(!html.includes('KILL IT IF'), 'must not use trade-stop wording for an unmeasured card');
});

test('verification strip carries measured/context status and GEX containment', () => {
  AppDesk._drawDedicatedOptionsFlow(sampleFlow(), body);
  const html = body.innerHTML;
  assert.ok(html.includes('VERIFICATION &amp; PROVENANCE'), 'missing verification strip');
  assert.ok(html.includes('FLOW BIAS: CONTEXT'), 'missing flow-bias context badge');
  assert.ok(html.includes('GEX WALLS: CONTEXT'), 'missing GEX context badge');
  assert.ok(html.includes('containment 48.4% (n=4683)'), 'missing measured GEX containment');
  assert.ok(html.includes('0DTE CARD: FWD LOG · n=1/200'), 'missing 0DTE forward-log status');
  assert.ok(html.includes('45-day chain'), 'missing chain window');
  assert.ok(html.includes('scorecard 2026-11-27T20:50:40'), 'missing scorecard timestamp');
  assert.ok(html.includes('Provenance:'), 'missing provenance footer');
  assert.ok(html.includes('cumulative session totals'), 'missing OI/premium note');
});

test('flow overclaims are removed', () => {
  AppDesk._drawDedicatedOptionsFlow(sampleFlow(), body);
  const html = body.innerHTML;
  assert.ok(!html.includes('Smart money'), 'must not claim smart money');
  assert.ok(!html.includes('ACTIONABLE PLAYBOOK'), 'must not claim an actionable playbook');
  assert.ok(!html.includes('AI FLOW INTELLIGENCE'), 'must not call the deterministic digest AI');
  assert.ok(!html.includes('INSTITUTIONAL QUANT'), 'must not claim institutional quant intelligence');
  assert.ok(html.includes('Largest Session-Notional Contracts'), 'missing honest whale title');
  assert.ok(html.includes('$1M+ Session Notional'), 'missing honest legend');
});

test('Split orders render as SPLIT, not BLOCK', () => {
  AppDesk._drawDedicatedOptionsFlow(sampleFlow(), body);
  const html = body.innerHTML;
  assert.ok(html.includes('>SPLIT<'), 'Split order must render as SPLIT');
  assert.ok(!html.includes('>BLOCK<'), 'Split order must not render as BLOCK');
});

test('JS fallback flow bias matches the Python classifier (P/C 0.84 / 56% calls = balanced)', () => {
  const flow = sampleFlow();
  delete flow.zero_dte_setup;
  flow.put_to_call = 0.84;
  flow.total_call_premium = 56_000_000;
  flow.total_put_premium = 44_000_000;
  AppDesk._drawDedicatedOptionsFlow(flow, body);
  const html = body.innerHTML;
  assert.ok(html.includes('STAND ASIDE (BALANCED)'), 'balanced flow must not flip to a directional card');
  assert.ok(!html.includes('CALL FLOW BIAS'), 'balanced flow must not render CALL FLOW BIAS');
});

test('zero open interest never renders a fake vol/OI multiple', () => {
  const flow = sampleFlow();
  flow.anomalies[0].open_interest = 0;
  flow.anomalies[0].vol_to_oi = 235000;
  AppDesk._drawDedicatedOptionsFlow(flow, body);
  const html = body.innerHTML;
  assert.ok(html.includes('OI 0'), 'zero OI must render OI 0');
  assert.ok(!html.includes('235000x'), 'zero OI must not render a fake multiple');
});

test('static page copy does not claim 90 days or institutional flow', () => {
  assert.ok(!PAGE_HTML.includes('90 Days'), 'page must not hardcode a 90-day chain window');
  assert.ok(!PAGE_HTML.includes('INSTITUTIONAL OPTIONS FLOW'), 'page must not claim institutional flow');
  assert.ok(PAGE_HTML.includes('prior-session open interest'), 'page must state OI is prior-session');
});

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
