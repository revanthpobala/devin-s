/*
 * Behavioural tests for the Index Plan modal, minimize/restore dock, and live-data Rev Chat handoff.
 *
 * Run: node tests/index_plan_modal.test.js
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = path.resolve(__dirname, '..');
const DESK_SRC = fs.readFileSync(path.join(ROOT, 'web', 'static', 'js', 'desk.js'), 'utf8');
const CHAT_SRC = fs.readFileSync(path.join(ROOT, 'web', 'static', 'js', 'chat.js'), 'utf8');
const BASE_CSS = fs.readFileSync(path.join(ROOT, 'web', 'static', 'css', 'base.css'), 'utf8');

let passed = 0;
let failed = 0;

async function test(name, fn) {
  try {
    await fn();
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
    placeholder: 'Ask Rev Chat...',
    value: '',
    innerText: '',
    style: { cssText: '', display: '', bottom: '' },
    onclick: null,
    onmousedown: null,
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return _html; },
    set(v) { _html = String(v); },
  });
  return el;
}

function createHarness(fetchImpl) {
  const els = {
    'rev-chat-input': makeEl('rev-chat-input'),
    'rev-chat-focus-badge': makeEl('rev-chat-focus-badge'),
    'rev-chat-focus-input': makeEl('rev-chat-focus-input'),
    'rev-chat-mode-badge': makeEl('rev-chat-mode-badge'),
    'rev-chat-header': makeEl('rev-chat-header'),
    'ticker-input': makeEl('ticker-input'),
  };
  const keyListeners = [];
  const doc = {
    getElementById: (id) => {
      if (els[id]) return els[id];
      const modal = els['index-plan-modal'];
      if (id === 'index-pretrade-result' && modal && modal.innerHTML.includes('id="index-pretrade-result"')) {
        els[id] = makeEl(id);
        return els[id];
      }
      return null;
    },
    createElement: () => makeEl('created'),
    querySelector: () => null,
    documentElement: {},
    addEventListener: (ev, fn) => { if (ev === 'keydown') keyListeners.push(fn); },
    body: {
      appendChild: (el) => { els[el.id] = el; },
    },
  };
  const store = {};
  const win = {
    AppState: { revChatHistory: [], revChatCrossTurns: [], currentDesk: 'today' },
    AppApi: { request: async () => ({}) },
  };
  const ctx = {
    window: win,
    document: doc,
    localStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; },
    },
    getComputedStyle: () => ({ getPropertyValue: () => '460' }),
    fetch: fetchImpl || (async () => ({ ok: false })),
    AbortController,
    setTimeout,
    clearTimeout,
    console,
  };
  ctx.window.window = win;
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(CHAT_SRC, ctx);
  vm.runInContext(DESK_SRC, ctx);
  ctx.AppDesk = win.AppDesk;
  ctx.AppChat = win.AppChat;
  return { AppDesk: win.AppDesk, AppChat: win.AppChat, win, els, keyListeners, store };
}

function sampleMatrix(overrides = {}) {
  const setup = Object.assign({
    symbol: 'SPY',
    asof_et: '2026-11-20 10:42:15 EST',
    session: 'RTH',
    spot: 702.5,
    vwap: 700.38,
    or_low: 699.1,
    or_high: 701.8,
    or_defined: true,
    pdl: 686.75,
    pdh: 718.29,
    lod: 698.5,
    hod: 703.2,
    rvol: 1.6,
    trend_15m: 'UP',
    iv_rank: 24.5,
    em: { priced: true, dollar: 4.2 },
    timing_gate: { allowed: true, code: 'MORNING', label: 'MORNING WINDOW' },
    intraday_plan: {
      state: 'TRIGGERED',
      setup_type: 'OR_BREAK',
      side: 'LONG',
      entry: 702.5,
      stop: 700.38,
      target_1: 706.7,
      rr: 1.98,
      em_used_pct: 48,
      gex_bias: 'EXPANSION_UP',
      gamma_flip: 700.0,
      put_wall: 690.0,
      call_wall: 710.0,
      option: { priced: true, structure: 'BULL_CALL_SPREAD', expiration: '2026-11-20', long_strike: 702, short_strike: 707, dte: 0, mid: 1.85, cost_usd: 185, r_at_t1: 1.7 },
    },
    swing_plan: { sma200: 680.0, atr14: 8.4, rsi2: 42 },
    opportunity: {},
    ai_summary: [
      { title: 'Dealer regime', tag: 'EXPANSION_UP', tone: 'purple', text: '-GEX above flip.' },
      { title: 'Plan read', tag: 'TRIGGERED', tone: 'cyan', text: 'OR_BREAK LONG live.' },
    ],
  }, overrides.setup || {});

  return {
    etfs: {
      SPY: Object.assign({
        symbol: 'SPY',
        spot: setup.spot,
        intraday_gex: {
          regime: 'NEGATIVE_GAMMA',
          net_gex_usd_per_1pct: -245000000,
          gamma_flip: 700.0,
          put_wall: 690.0,
          call_wall: 710.0,
        },
        options_flow: { sentiment: 'Bullish', put_call_ratio: 0.68 },
        index_setup: setup,
      }, overrides.rec || {}),
    },
  };
}

(async () => {
  console.log('\nINDEX PLAN MODAL & LIVE CHAT HANDOFF');

  await test('base.css defines --bg-main in both light and dark themes so the modal is opaque', () => {
    const matches = BASE_CSS.match(/--bg-main\s*:/g) || [];
    assert.strictEqual(matches.length, 2, 'expected --bg-main in :root and [data-theme="dark"]');
  });

  await test('opening modal renders Discuss + quick-ask chips only when plan data exists', () => {
    const h = createHarness();
    h.AppDesk.openIndexPlanModal('SPY');
    assert.ok(!elsHasDiscuss(h), 'no Discuss button when plan missing');

    h.AppDesk._etfFlowData = sampleMatrix();
    h.AppDesk.openIndexPlanModal('SPY');
    const html = h.els['index-plan-modal'].innerHTML;
    assert.ok(html.includes('discussIndexPlan(\'SPY\',\'discuss\')'), 'header Discuss rendered');
    assert.ok(html.includes('discussIndexPlan(\'SPY\',\'option\')'), 'option chip rendered');
    assert.strictEqual(h.els['index-plan-modal'].style.display, 'flex');
  });

  await test('backdrop click minimizes to dock, drag-out does not, Escape minimizes, Close kills both', () => {
    const h = createHarness();
    h.AppDesk._etfFlowData = sampleMatrix();
    h.AppDesk.openIndexPlanModal('SPY');
    const modal = h.els['index-plan-modal'];

    // Drag starting inside modal and releasing on backdrop must NOT minimize
    modal.onmousedown({ target: {} });
    modal.onclick({ target: modal });
    assert.strictEqual(modal.style.display, 'flex', 'drag-out must not minimize');

    // Genuine press + release on backdrop minimizes to dock above dossier dock
    modal.onmousedown({ target: modal });
    modal.onclick({ target: modal });
    const dock = h.els['index-plan-dock'];
    assert.strictEqual(modal.style.display, 'none');
    assert.strictEqual(dock.style.display, 'flex');
    assert.strictEqual(dock.style.bottom, '76px');
    assert.ok(dock.innerHTML.includes('SPY'));

    // Restore refreshes modal from latest polled data and preserves pre-trade result
    delete h.els['index-pretrade-result'];
    const pre = h.win.window ? null : null;
    h.els['index-pretrade-result'] = makeEl('index-pretrade-result');
    h.els['index-pretrade-result'].innerHTML = '<b>BLOCKED</b>';
    h.AppDesk._etfFlowData = sampleMatrix({ setup: { spot: 709.99 } });
    h.AppDesk.restoreIndexPlanModal();
    assert.strictEqual(dock.style.display, 'none');
    assert.strictEqual(modal.style.display, 'flex');
    assert.ok(h.els['index-pretrade-result'].innerHTML.includes('BLOCKED'), 'pretrade banner preserved');

    // Escape key minimizes when open
    h.keyListeners.forEach((fn) => fn({ key: 'Escape' }));
    assert.strictEqual(modal.style.display, 'none');
    assert.strictEqual(dock.style.display, 'flex');

    // Close hides both modal and dock
    h.AppDesk.closeIndexPlanModal();
    assert.strictEqual(modal.style.display, 'none');
    assert.strictEqual(dock.style.display, 'none');
  });

  await test('discussIndexPlan force-fetches live RTH GEX + structure and passes $SPY to Rev Chat', async () => {
    const fetchedUrls = [];
    let sentPrompt = null;
    let sentSym = null;
    const freshMatrix = sampleMatrix({ setup: { spot: 705.25, session: 'RTH' } });
    const h = createHarness(async (url) => {
      fetchedUrls.push(url);
      return { ok: true, json: async () => ({ status: 'ok', matrix: freshMatrix }) };
    });
    // Seed stale cached data to prove the fresh force=true payload wins
    h.AppDesk._etfFlowData = sampleMatrix({ setup: { spot: 690.00, session: 'CLOSED' } });
    h.AppDesk.openIndexPlanModal('SPY');
    h.AppChat.sendRevChatMsg = async (p) => { sentPrompt = p; };
    const origOpen = h.AppChat.openChatWithPrompt.bind(h.AppChat);
    h.AppChat.openChatWithPrompt = (p, s) => { sentSym = s; origOpen(p, s); };

    await h.AppDesk.discussIndexPlan('SPY', 'option');

    assert.deepStrictEqual(fetchedUrls, ['/api/desk/etf-flow?force=true']);
    assert.strictEqual(sentSym, 'SPY');
    assert.ok(sentPrompt.includes('$SPY $705.25 · session RTH'), 'uses fresh RTH spot, not stale $690');
    assert.ok(sentPrompt.includes('VWAP $700.38') && sentPrompt.includes('OR $699.10-$701.80'), 'includes RTH structure');
    assert.ok(sentPrompt.includes('Dealer GEX (live intraday): NEGATIVE_GAMMA · net $-245.0M/1% · flip $700.00 · walls P $690.00 / C $710.00'), 'includes live intraday GEX');
    assert.ok(sentPrompt.includes('Intraday setup (TRIGGERED OR_BREAK): entry $702.50, stop $700.38, T1 $706.70, R:R 1.98'), 'includes active RTH trigger');
    assert.ok(sentPrompt.includes('Option: BULL_CALL_SPREAD 2026-11-20 702/707 (0DTE), mid $1.85, max loss $185'), 'includes priced option');
    assert.strictEqual(h.els['index-plan-modal'].style.display, 'none', 'closes modal');
  });

  await test('discussIndexPlan tags off-hours GEX honestly and falls back cleanly on fetch failure', async () => {
    let sentPrompt = null;
    const h = createHarness(async () => { throw new Error('network down'); });
    h.AppDesk._etfFlowData = sampleMatrix({
      setup: {
        session: 'CLOSED',
        intraday_plan: {
          state: 'NEXT_SESSION',
          setup_type: 'NEXT_SESSION',
          branches: [{ label: 'LONG RECLAIM', entry: 724.6, stop: 711.98, target_1: 750.0, rr: 2.01 }],
        },
        opportunity: {
          structure: 'BULL_CALL_SPREAD',
          option: { priced: true, structure: 'BULL_CALL_SPREAD', expiration: '2026-12-18', long_strike: 695, short_strike: 719, mid_debit: 12.21, max_loss: 1221, r_at_t1: 1.9 },
        },
      },
      rec: { intraday_gex: { regime: 'UNAVAILABLE' } },
    });
    h.AppChat.sendRevChatMsg = async (p) => { sentPrompt = p; };

    await h.AppDesk.discussIndexPlan('SPY', 'discuss');

    assert.ok(sentPrompt.includes('Dealer GEX: unavailable outside RTH (intraday GEX & 0DTE tape only run during RTH)'), 'off-hours GEX caveat');
    assert.ok(sentPrompt.includes('Branch LONG RECLAIM: entry $724.6, stop $711.98, T1 $750, 2.01R'), 'next-session branch');
    assert.ok(sentPrompt.includes('Option: BULL_CALL_SPREAD 2026-12-18 695/719, mid $12.21, max loss $1221'), 'falls back to opportunity.option mid_debit/max_loss');
    assert.ok(sentPrompt.includes('intraday GEX & 0DTE quotes only update during RTH'), 'off-hours framing note');
  });

  await test('openChatWithPrompt(prompt, sym) exits sticky _portfolioMode so $SPY is never hijacked', () => {
    const h = createHarness();
    h.AppChat.enterPortfolioMode();
    assert.strictEqual(h.AppChat._portfolioMode, true);
    h.AppChat.sendRevChatMsg = async () => {};

    h.AppChat.openChatWithPrompt('Here is the live $SPY index plan read...', 'SPY');

    assert.strictEqual(h.AppChat._portfolioMode, false, 'sticky portfolio mode cleared');
    assert.strictEqual(h.win.AppState.revChatFocusTicker, 'SPY', 'focus set to SPY');
  });

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
})();

function elsHasDiscuss(h) {
  return h.els['index-plan-modal'].innerHTML.includes('discussIndexPlan');
}
