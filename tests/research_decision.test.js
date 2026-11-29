// Source guards for the Decision tab (research_report.js) and the real-candle chart
// (trade_level_graph.js). Run: node tests/research_decision.test.js

const fs = require('fs');
const path = require('path');
const assert = require('assert');

const rd = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'js', 'research_report.js'), 'utf8');
const tlg = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'js', 'trade_level_graph.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'research.html'), 'utf8');

// 1. Decision module fetches the structured report and real candles — never synthetic bars.
assert.ok(rd.includes('/report-json'), 'report-json endpoint not used');
assert.ok(rd.includes('/candles'), 'candles endpoint not used');
assert.ok(!/Math\.random|Math\.sin/.test(rd), 'synthetic price noise found in research_report.js');
assert.ok(!/_generateHistoricalBars|generateHistoricalBars/.test(tlg),
          'synthetic bar generator still present in trade_level_graph.js');
assert.ok(tlg.includes('/candles'), 'trade_level_graph.js does not fetch real candles');

// 2. All decision codes (including defined-risk options & short labels) are styled.
['BUY_NOW', 'BUY_OPTIONS_NOW', 'BUY_ON_PULLBACK', 'WAIT', 'HOLD', 'SELL', 'SELL_NOW', 'SELL_ON_RALLY', 'AVOID'].forEach(k =>
  assert.ok(rd.includes(k), `decision code ${k} unhandled`));

// 3. All six horizons render.
['1W', '1M', '3M', '6M', '1Y', 'MULTI_YEAR'].forEach(k =>
  assert.ok(rd.includes(`'${k}'`), `horizon ${k} missing`));

// 4. Sections the plan requires are all rendered.
['scenarios_bbb', 'catalysts', 'horizons', 'quant', 'sources', 'wrong_if',
 'vs_alternatives', 'options_menu', 'audit'].forEach(k =>
  assert.ok(rd.includes(k), `report field ${k} not rendered`));

// 4b. Plan components exist: range toggle, context levels, earnings markers,
// scenario axis bar, horizon whisker, catalyst timeline, drawdown + earnings
// histogram, RS bars, freshness badge, kind badges, intraday out-of-scope.
['rd-range', 'context_levels', 'median_move', 'rd-whisk', 'drawdownSvg',
 'earningsHist', 'rsBar', 'rd-kind', 'INTRADAY', 'generated_at', 'rd-drawer'].forEach(k =>
  assert.ok(rd.includes(k), `decision component ${k} missing`));
assert.ok(rd.includes('sma(closes'), 'MA series not computed');

// 5. The tab is wired into research.html.
assert.ok(html.includes("id=\"tab-dec-btn\""), 'decision tab button missing');
assert.ok(html.includes("tab === 'dec'"), 'decision tab branch missing');
assert.ok(html.includes('research_report.js'), 'research_report.js not included');
assert.ok(html.includes('research_report.css'), 'research_report.css not included');
assert.ok(html.includes('ResearchDecision.render'), 'render call missing');
assert.ok(html.includes('has_report_json'), 'default-tab flag unused');

// 6. The empty state is honest — it must not render a fake report.
assert.ok(rd.includes('No Decision Report'), 'honest empty state missing');

// 7. SHORT-side rendering guards (AAOI regression): invalidation direction, worst-case stop width, and SVG profit zones.
assert.ok(rd.includes("daily close ${invDir}"), 'riskPanel invalidation must honor SHORT vs LONG side');
assert.ok(rd.includes("isShort ? 'entry high' : 'entry low'"), 'stop width label must use entry high on SHORT');
assert.ok(tlg.includes('Math.min(yEntry, yT1)'), 'trade_level_graph profit zone 1 must use Math.min for SHORT');
assert.ok(tlg.includes('Math.min(yT1, yT2)'), 'trade_level_graph profit zone 2 must use Math.min for SHORT');

// 8. Dossier page wiring guards (no dangling loadReport/showToast, dec/debate URL routing, 1M UNFAV header pill).
assert.ok(!/(?<![.\w$])loadReport\s*\(/.test(html), 'undefined loadReport() call present in research.html');
assert.ok(!/(?<![.\w$])showToast\s*\(/.test(html), 'undefined showToast() call present in research.html');
assert.ok(html.includes('id="hdr-unfav-pill"'), '1M UNFAV header pill missing in research.html');
assert.ok(html.includes("'dec', 'debate'"), 'parseUrlParams must recognize dec and debate sub-paths');

// 9. Behavioral verification of ResearchDecision & TradeLevelGraph across new workstream fields.
const vm = require('vm');
(async () => {
  const el = { dataset: {}, innerHTML: '', querySelector: () => null, querySelectorAll: () => [] };
  const sampleRep = {
    ticker: 'TEST', date: '2026-11-27', side: 'LONG', kind: 'computed',
    horizon_1m_conflict: true,
    decision: { code: 'BUY_ON_PULLBACK', label: 'BUY ON PULLBACK', why: ['Zone holds above [L:MA200] and DYNAMIC_STRUCTURAL_STOP [S1]'] },
    style: { best_fit: 'SWING', reason: 'pullback' },
    verdict: 'STALK', veto: 'NONE', veto_fact: '',
    as_of: { close: 105.0, close_date: '2026-11-27', live: 105.5, generated_at: '2026-11-27T16:10:00' },
    levels: {
      entry_low: { name: 'PINE_ZONE_LOW', price: 100.0, source: 'Pine', kind: 'computed' },
      entry_high: { name: 'PINE_ZONE_HIGH', price: 102.0, source: 'Pine', kind: 'computed' },
      stop: { name: 'ATR_FLOOR_STOP', price: 95.0, source: 'ATR', kind: 'computed' },
      target_1: { name: 'PINE_TARGET', price: 118.0, source: 'Pine', kind: 'computed' },
    },
    thesis: ['Core AWS engine intact above [L:MA200] with stop at DYNAMIC_STRUCTURAL_STOP [S1].'],
    earnings: { date: '2027-02-04', days: 46, stance: 'HOLD_THROUGH', rationale: 'Outside 21-bar window [S2].', median_move: 3.5 },
    quant: {
      spy_regime: { spy: 728.32, sma200: 730.98, above_200sma: false, phase: 'REBOUND_RECOVERY', swing_gate_open: true, r21: -2.1 },
      vix: 18.2,
    },
    catalysts: [{ date: '2026-12-10', event: 'CPI print [S0]', if_good: 'rallies above PINE_TARGET [S0]', if_bad: 'tests [L:MA200]' }],
    scenarios_bbb: [
      { case: 'BEAR', price: 95.0, by: '2027-01-15', pct_from_ref: -10.0, odds: { pct: 25, n: 200 }, drivers: ['hawkish FOMC [S0]'], assumptions: ['loses [L:KEY_SUPPORT_1]'] },
      { case: 'BULL', price: 118.0, by: '2027-01-15', pct_from_ref: 11.8, odds: { pct: 42, n: 200 }, drivers: ['clears DARVAS_BOX_TOP [S1]'], assumptions: ['holds [L:MA200]'] },
    ],
    audit: {
      checks_passed: true, fails: [], adversary: 'PASS', adversary_revised: true, adversary_first_fail: 'initial stop < 1.25 ATR',
      withheld: [
        'stop snapped PINE_STOP -&gt; ATR_FLOOR_STOP (96.20 -&gt; 95.00): inside the 1.25 ATR noise floor',
        'scenarios[0]: normalized (stop moved)',
        'scenario dropped (scenarios[1]: R:R 0.84 below 2)',
        'vs_alternatives withheld (cites pine stop)',
        'market_context[0]: 99.9 not in cited S0',
      ],
      unverified_fields: ['horizons.6M.why', 'tag<raw>'],
      traces: [{ field: 'thesis[0]', number: '200' }],
    },
  };
  const ctx = {
    window: { State: { reportData: { live_price: 105.5 } } },
    document: { documentElement: { getAttribute: () => 'dark' }, getElementById: () => ({ innerText: '' }) },
    fetch: async (url) => url.includes('/report-json') ? { ok: true, json: async () => sampleRep } : { ok: false },
    console, Date, Math, Number, String, Boolean, Array, Object, Set, Map, RegExp, parseInt, parseFloat, isNaN, encodeURIComponent,
  };
  vm.createContext(ctx);
  vm.runInContext(rd, ctx);
  await ctx.window.ResearchDecision.render(el, 'TEST', '2026-11-27');
  const out = el.innerHTML;

  // 4-phase SPY regime chip overrides binary below-200SMA contradiction
  assert.ok(out.includes('SPY Rebound recovery · swing gate OPEN'), '4-phase SPY regime chip missing');
  // 1M UNFAV hero pill
  assert.ok(out.includes('>1M UNFAV<'), '1M UNFAV hero pill missing');
  // Core thesis + earnings stance rendered; [L:MA200] chip stays uppercase MA200, AWS stays AWS, bare DYNAMIC_STRUCTURAL_STOP becomes chip
  assert.ok(out.includes('Core thesis & earnings stance'), 'Core thesis card missing');
  assert.ok(out.includes('<b>hold through</b>'), 'earnings stance missing');
  assert.ok(out.includes('<span class="rd-tok rd-tok-lvl">MA200</span>'), '[L:MA200] chip must stay uppercase MA200');
  assert.ok(out.includes('<span class="rd-tok rd-tok-lvl">DYNAMIC STRUCTURAL STOP</span>'), 'bare level constant must become chip');
  assert.ok(out.includes('AWS'), 'ordinary uppercase acronym AWS must stay untouched');
  // No raw [S..]/[L:..]/[DW:..] anywhere including SVG <title>
  assert.ok(!/\[(?:S\d+|L:[^\]]+|DW:[^\]]+)\]/.test(out), 'raw provenance token leaked into HTML or SVG title');
  // Audit split: 1 citation-withheld, 2 rescues, 2 drops, 2 unverified (escaped), adversary revision pill
  assert.ok(out.includes('1 withheld lines (numbers in no source)'), 'genuine withheld count wrong');
  assert.ok(out.includes('2 contract rescues'), 'contract rescues count wrong');
  assert.ok(out.includes('2 scenarios dropped'), 'dropped scenarios count wrong');
  assert.ok(out.includes('2 unverified fields'), 'unverified fields drawer missing');
  assert.ok(out.includes('tag&lt;raw&gt;') && !out.includes('tag<raw>'), 'unverified_fields must be HTML-escaped');
  assert.ok(out.includes('adversary fail → writer revised → pass'), 'adversary revision badge missing');

  // TradeLevelGraph: SHORT status + MANAGE NO_ENTRY + dynamic target %
  const tlgCtx = { window: {}, document: {}, console };
  vm.createContext(tlgCtx);
  vm.runInContext(tlg, tlgCtx);
  const TLG = tlgCtx.window.TradeLevelGraph;

  const managePlan = TLG.parsePlan({
    ticker: 'AMZN', live_price: 255.0, spot_price: 254.24,
    watch_levels: { kind: 'MANAGE', verdict: 'HOLD', shares_plan: { side: 'LONG', entry_type: 'NO_ENTRY', entry_zone_low: 0, entry_zone_high: 0, tactical_stop: 224.6, target_1: 266.63, target_2: 274.0 } },
    arbitration_md: 'Resting GTC Limit @ $245.00',
  });
  assert.strictEqual(managePlan.noEntry, true, 'MANAGE NO_ENTRY must set noEntry=true');
  assert.strictEqual(managePlan.entryPrice, null, 'MANAGE NO_ENTRY must not fabricate entryPrice');
  const manageHtml = TLG.renderLevelGraphHtml({
    ticker: 'AMZN', live_price: 255.0, spot_price: 254.24,
    watch_levels: { kind: 'MANAGE', verdict: 'HOLD', shares_plan: { side: 'LONG', entry_type: 'NO_ENTRY', entry_zone_low: 0, entry_zone_high: 0, tactical_stop: 224.6, target_1: 266.63, target_2: 274.0 } },
  });
  assert.ok(!manageHtml.includes('GTC LIMIT'), 'MANAGE NO_ENTRY must not render GTC LIMIT');
  assert.ok(manageHtml.includes('MANAGE — NO NEW ENTRY'), 'MANAGE label missing');

  const shortHtml = TLG.renderLevelGraphHtml({
    ticker: 'AXON', live_price: 368.0, spot_price: 365.45,
    watch_levels: { side: 'SHORT', verdict: 'STALK', shares_plan: { side: 'SHORT', entry_type: 'LIMIT', entry_zone_low: 385.55, entry_zone_high: 391.54, tactical_stop: 421.46, target_1: 289.69 } },
  });
  assert.ok(shortHtml.includes('Rally: +$17.55'), 'SHORT plan below zone must show rally distance');
  assert.ok(shortHtml.includes('Daily close above $421.46'), 'SHORT directive must say Daily close above stop');
  assert.ok(!shortHtml.includes('$--'), 'missing target_2 must not render $--');

  const hitPlan = TLG.parsePlan({
    ticker: 'NVDA', live_price: 130.0, spot_price: 100.0,
    watch_levels: { side: 'LONG', shares_plan: { side: 'LONG', entry_type: 'LIMIT', entry_zone_low: 98.0, entry_zone_high: 100.0, tactical_stop: 90.0, target_1: 125.0 } },
  });
  assert.strictEqual(hitPlan.liveStatusBadge, '🏁 TARGET 1 HIT (+25.0%)', 'T1 hit badge must use computed reward1Pct');

  // IEEE-754 exact 2.00R boundary (SOXQ: (79.57-68.23)/(68.23-62.56) = 1.9999999999999996) + gate-rejected directives
  const soxqHtml = TLG.renderLevelGraphHtml({
    ticker: 'SOXQ', live_price: 71.86, spot_price: 72.41,
    watch_levels: {
      side: 'LONG', verdict: 'CASH_SKIP', level_gate_rejected: true,
      gate_reasons: ['level gate: stop $62.5600 exceeds max allowed stop $61.9000'],
      shares_plan: { side: 'LONG', entry_type: 'LIMIT', entry_zone_low: 68.23, entry_zone_high: 68.23, tactical_stop: 62.56, target_1: 79.57 },
    },
  });
  assert.ok(soxqHtml.includes('Institutional Pass') && !soxqHtml.includes('Sub-2.0R Geometry'), 'exact 2.00R float must pass >= 2.0R check');
  assert.ok(soxqHtml.includes('0% — Level Gate Rejected') && soxqHtml.includes('Gate rejected — do NOT place order'), 'gate-rejected plan must not tell user to place GTC limit or allocate 25%');

  // Vertical badge collision avoidance when T1 and T2 sit closely together (SPCX $144.92 vs $147.60)
  const spcxHtml = TLG.renderLevelGraphHtml({
    ticker: 'SPCX', live_price: 132.66, spot_price: 133.59,
    watch_levels: {
      side: 'LONG', verdict: 'STALK',
      shares_plan: { side: 'LONG', entry_type: 'LIMIT', entry_zone_low: 122.54, entry_zone_high: 122.54, tactical_stop: 111.35, target_1: 144.92, target_2: 147.60 },
    },
  });
  const badgeYs = [...spcxHtml.matchAll(/transform="translate\(\d+,\s*([\d.]+)\)"/g)].map(m => parseFloat(m[1]));
  assert.ok(badgeYs.length >= 4, 'expected 4 right-side callout badges');
  for (let i = 1; i < badgeYs.length; i++) {
    assert.ok(Math.abs(badgeYs[i] - badgeYs[i - 1]) >= 31.5, `right-side callout badges overlapped: ${badgeYs.join(', ')}`);
  }
  assert.ok(spcxHtml.includes('-7.6%'), 'SPCX pullback % from live $132.66 to $122.54 must divide by livePrice (-7.6%), not entryPrice (-8.3%)');

  const cpayPlan = TLG.parsePlan({
    ticker: 'CPAY', live_price: 458.30, spot_price: 458.30,
    watch_levels: { side: 'LONG', verdict: 'STALK', shares_plan: { side: 'LONG', entry_type: 'LIMIT', entry_zone_low: 433.67, entry_zone_high: 433.67, tactical_stop: 417.50, target_1: 466.01 } },
  });
  assert.ok(cpayPlan.liveStatusBadge.includes('-5.4%'), `CPAY pullback from 458.30 to 433.67 is -5.4%, got: ${cpayPlan.liveStatusBadge}`);

  console.log('research_decision tests: all assertions passed');
})().catch(err => { console.error(err); process.exit(1); });
