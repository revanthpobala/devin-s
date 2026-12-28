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
    plain_summary: [
      { title: 'Bottom line', tag: 'TODAY', tone: 'green', text: 'A short-term upside setup is active near $702.50.' },
      { title: 'What to watch', tag: 'NEXT', tone: 'cyan', text: 'Watch $700.38.' },
    ],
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
    assert.ok(html.includes('discussIndexPlan(\'SPY\',\'plain\')'), 'explain-simply chip rendered');
    assert.ok(html.includes('discussIndexPlan(\'SPY\',\'option\')'), 'option chip rendered');
    assert.ok(html.includes('IN PLAIN ENGLISH'), 'plain-English card rendered');
    assert.ok(html.includes('A short-term upside setup is active near $702.50.'), 'plain-English text rendered');
    assert.ok(html.indexOf('IN PLAIN ENGLISH') < html.indexOf('TECHNICAL PLAN READ'), 'plain-English card appears before technical read');
    assert.ok(html.includes('Proof status is shown separately on each setup'), 'footer avoids one-lane proof generalization');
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

    await h.AppDesk.discussIndexPlan('SPY', 'plain');
    assert.ok(sentPrompt.includes('plain, simple language'), 'plain ask carries the plain-language instruction');
    assert.ok(sentPrompt.includes('do not invent, round, or estimate any numbers'), 'plain ask pins the LLM to payload levels');
    assert.ok(sentPrompt.includes('Plain read — Bottom line: A short-term upside setup is active near $702.50.'), 'plain ask feeds the deterministic plain read as grounding');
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

  await test('condor stop strings with < and > are HTML-escaped and formatRegimeLabel reflects 0DTE regime', async () => {
    const h = createHarness(async () => ({
      ok: true,
      json: async () => ({
        permitted: true, verdict: 'PERMITTED', ticker: 'SPY', requested_side: 'CONDOR', spot: 721.9,
        why: '0DTE Iron Condor triggered',
        plan: { structure: 'IRON_CONDOR', entry: 721.9, stop: '<713 / >725 (5m close)', target_1: 0.68, rr: 0.37,
                contracts: 2, risk_usd: 730, option: { legs_label: '708/713P · 725/730C', mid_credit: 1.35 } },
      }),
    }));
    h.AppDesk._etfFlowData = sampleMatrix();
    h.AppDesk.openIndexPlanModal('SPY');
    await h.AppDesk.checkPreTrade('SPY', 'CONDOR');
    const preHtml = h.els['index-pretrade-result'].innerHTML;
    assert.ok(preHtml.includes('&lt;713 / &gt;725'), 'angle brackets escaped so DOM never eats <713 / >');

    const flowBody = makeEl('standalone-options-flow-body');
    h.AppDesk._drawDedicatedOptionsFlow({
      ticker: 'SPY', underlying_price: 721.9, flow_sentiment: 'Neutral', sentiment_label: 'Balanced',
      put_to_call: 0.84, total_call_premium: 860e6, total_put_premium: 684e6, anomalies: [],
      zero_dte_setup: {
        verdict: 'TAKE_CONDOR', verdict_label: '0DTE IRON CONDOR (UNMEASURED)',
        play: 'SPY 0DTE 708/713P · 725/730C Iron Condor',
        entry: '$1.35 net credit', stop: '<$713 or >$725 (5m close)', target1: '50% credit', expiry: '0DTE',
      },
    }, flowBody);
    assert.ok(flowBody.innerHTML.includes('&lt;$713 or &gt;$725'), '0DTE card escapes < and > in stop');

    const lbl = h.AppDesk.formatRegimeLabel({
      master_regime: 'DEFENSIVE_PULLBACK',
      intraday_regime: 'PINNED_RANGE',
      intraday_regime_config: { short_title: 'Pinned Range (+GEX)', icon: '🎯', tone: 'blue' },
    }, true);
    assert.strictEqual(lbl, '🎯 0DTE Pinned Range (+GEX)');

    const cardHtml = h.AppDesk.renderEtfFlowTab({
      master_regime: 'DEFENSIVE_PULLBACK',
      etfs: {
        SPY: {
          spot: 724.14, change_pct_1d: 4.98, is_extended_hours: true, flow_pressure: 'SELL_PRESSURE',
          options_flow: null,
          gex: { regime: 'SHORT_GAMMA', gamma_flip: 743.54, call_wall: 750, put_wall: 700 },
          intraday_gex: { regime: 'UNKNOWN' },
          index_setup: {
            symbol: 'SPY', spot: 724.14, session: 'CLOSED',
            intraday_plan: {
              state: 'NEXT_SESSION', setup_type: 'NEXT_SESSION',
              branches: [
                { label: 'SHORT BREAKDOWN', side: 'SHORT', entry: 710.64, stop: 716.42, target_1: 700.0, rr: 1.84 },
                { label: 'LONG RECLAIM', side: 'LONG', entry: 730.87, stop: 725.09, target_1: 750.0, rr: 3.31 },
              ],
            },
            active_trades: [
              { symbol: 'SPY', state: 'ARMED', side: 'LONG', structure: 'LONG RECLAIM' },
              { symbol: 'SPY', state: 'ARMED', side: 'SHORT', structure: 'SHORT BREAKDOWN' },
            ],
          },
        },
        QQQ: {}, IWM: {}, SMH: {},
      },
    });
    assert.ok(!cardHtml.includes('Lit Sweeps Tape'), 'static Lit Sweeps Tape badge removed');
    assert.ok(!cardHtml.includes('Heavy Put Flow') && cardHtml.includes('Chain Flow Unavailable'), 'null options_flow never fabricates Heavy Put Flow');
    assert.ok(cardHtml.includes('+4.98% EXT'), 'extended-hours percentage tagged');
    assert.ok(cardHtml.includes('LONG RECLAIM') && cardHtml.includes('SHORT BREAKDOWN'), 'both next-session triggers shown on card');
    assert.ok(!cardHtml.includes('+1 trade'), 'already-displayed branches do not claim extra hidden trade');

    const boardHtml = h.AppDesk.renderEtfFlowTab({
      master_regime: 'EXPANSION_BEARISH',
      intraday_regime: 'EXPANSION_BEARISH',
      is_rth: false,
      as_of_et: '09:48:58 AM ET',
      active_trades: [
        { symbol: 'QQQ', horizon: '0-2 DTE', state: 'ARMED', side: 'SHORT', structure: 'OR_BREAKOUT_STOP',
          measured: false, measurement: { status: 'MEASURED_NEGATIVE', badge: 'BLOCKED (NEG EV · -0.23R)', source: 'index_rule_labels' } },
        { symbol: 'SPY', horizon: '0DTE', state: 'ARMED', side: 'CONDOR', structure: 'IRON_CONDOR',
          measured: false, measurement: { status: 'FORWARD_LOG', badge: 'FWD LOG · n=1/200', source: 'forward_lane_scorecard' } },
      ],
      etfs: { SPY: { spot: 718.12 }, QQQ: { spot: 640.62 }, IWM: {}, SMH: {} },
    });
    assert.ok(boardHtml.includes('BLOCKED (NEG EV · -0.23R)'), 'active trades board surfaces negative-EV badge instead of UNMEASURED');
    assert.ok(boardHtml.includes('FWD LOG · n=1/200'), 'active trades board surfaces forward-log count');
    assert.ok(boardHtml.includes('0-1DTE NEXT-SESSION GAMMA') && boardHtml.includes('snapshot · 09:48:58 AM ET'),
      'empty session list obeys is_rth=false and uses server-formatted ET timestamp');
  });

  await test('SPX cash index opens Index Structure modal and Rev Chat handoff from index_gex', async () => {
    const spxMatrix = {
      master_regime: 'EXPANSION_BULLISH',
      etfs: { SPY: {}, QQQ: {}, IWM: {}, SMH: {} },
      index_gex: {
        SPX: {
          symbol: 'SPX',
          spot: 7403.85,
          intraday_gex: { regime: 'LOW_CONFIDENCE', gamma_flip: 7397.18, call_wall: 7450, put_wall: 7395 },
          gex: { regime: 'LONG_GAMMA', gamma_flip: 7335.12, call_wall: 7500, put_wall: 7300 },
          index_setup: {
            symbol: 'SPX',
            spot: 7403.85,
            session: 'RTH',
            vwap: null,
            or_low: 7379.1,
            or_high: 7404.2,
            or_defined: true,
            timing_gate: { code: 'MIDDAY', label: 'Midday gate (11:00-14:45)', allowed: true },
            measurement: { status: 'MEASURED_NEGATIVE', badge: 'BLOCKED (NEG EV · -0.23R)' },
            intraday_plan: { state: 'WAIT', setup_type: 'FAILED_BREAKOUT', why: 'no VWAP/volume tape' },
            swing_plan: { state: 'FLAT', sma200: 7370.0, atr14: 62.5, rsi2: 95 },
            plain_summary: [{ title: 'Bottom line', tag: 'TODAY', tone: 'muted', text: 'No valid short-term trade is available right now.' }],
            ai_summary: [{ title: 'Dealer regime', tag: 'NEUTRAL', tone: 'purple', text: 'GEX book unavailable or neutral.' }],
            vol_context: { front_dte: 0, atm_iv_30d: 11.1, hv30: 28.8, iv_hv_spread: -17.7, skew_25d_0dte: 0.5, vix: 15.86 },
            condor_plan: {
              state: 'ARMED', horizon: '0DTE', floor_anchor: 7380, ceiling_anchor: 7420,
              option: { structure: 'IRON_CONDOR', expiration: '2026-12-28', dte: 0, legs_label: '7375/7380P · 7420/7425C',
                        mid_credit: 1.5, max_profit: 150, max_loss: 350, lower_breakeven: 7378.5, upper_breakeven: 7421.5,
                        greeks: { delta: -0.02, theta_usd: 18, vega_usd: -4 }, priced: true },
            },
          },
        },
      },
    };
    const h = createHarness(async () => ({ ok: true, json: async () => ({ matrix: spxMatrix }) }));
    let capturedPrompt = null;
    h.AppChat.openChatWithPrompt = (prompt, sym) => { capturedPrompt = { prompt, sym }; };
    h.AppDesk._etfFlowData = spxMatrix;
    h.AppDesk.openIndexPlanModal('SPX');
    const html = h.els['index-plan-modal'].innerHTML;
    assert.ok(html.includes('SPX') && html.includes('Index Structure &amp; Trade Plan'), 'modal header shows SPX');
    assert.ok(html.includes('IN PLAIN ENGLISH') && html.includes('TECHNICAL PLAN READ'), 'modal renders both summaries');
    assert.ok(html.includes('IV30 11.1%') && html.includes('HV30 28.8%') && html.includes('IV-HV -17.7pt') && html.includes('VIX 15.86'),
      'modal stats row renders vol_context');
    assert.ok(html.includes('Δ -0.02') && html.includes('Θ $18/d') && html.includes('ν $-4/1%IV'),
      'modal option line renders net Greeks');
    await h.AppDesk.discussIndexPlan('SPX', 'discuss');
    assert.ok(capturedPrompt && capturedPrompt.sym === 'SPX' && capturedPrompt.prompt.includes('$SPX'),
      'discussIndexPlan hands live SPX context to Rev Chat');
  });

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
})();

function elsHasDiscuss(h) {
  return h.els['index-plan-modal'].innerHTML.includes('discussIndexPlan');
}
