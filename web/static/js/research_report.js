/* research_report.js — Decision tab renderer for the structured {T}_report.json.
   All LLM/grounded text arrives HTML-escaped from the backend; it is safe to inject
   as text content. For attribute contexts (title=...) use atq(): the server escapes
   <>& but leaves quotes literal, so they are entity-escaped here. */
window.ResearchDecision = (() => {

  const esc = (t) => String(t == null ? '' : t); // already entity-escaped server-side
  const hesc = (t) => String(t == null ? '' : t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const atq = (t) => esc(t).replace(/"/g, '&quot;'); // safe inside title="..."
  // Single-pass provenance & bare-level formatter so injected <span> tags (e.g. [L:MA200]) are
  // never re-scanned and ordinary uppercase prose words (CLOSE, AWS, FOMC, CPI, HOLD) stay untouched.
  const TOK_RE = /\[S(\d+)\]|\[L:([^\]]+)\]|\[DW:([^\]]+)\]|\b((?:DYNAMIC|PIVOT|GAP|KEY|SWING|HTF|VP|OPT|CONF|RSI2|PINE|ATR|RR|AVWAP|DARVAS|PREV|HIGH_52W|LOW_52W)_[A-Z0-9_]+)\b/g;
  // Plain-text tooltips (SVG <title>): strip provenance tags, humanize bare underscored levels.
  const stripTokens = (t) => esc(t)
    .replace(/\b([A-Z][A-Z0-9_]{2,})\s+\[L:\1\]/g, '$1')
    .replace(TOK_RE, (_, s, l, dw, bare) => bare ? bare.toLowerCase().replace(/_/g, ' ') : (l ? l.replace(/_/g, ' ') : ''))
    .replace(/\s{2,}/g, ' ')
    .trim();
  // Format bracketed provenance markers ([S8], [L:LOW_52W], [DW:MA 20 Fast]), bare level constants & leading ISO dates
  const fmtTokens = (t) => esc(t)
    .replace(/^(\d{4}-\d{2}-\d{2}):\s*/, '<span class="rd-tok rd-tok-date">$1</span>')
    .replace(/\b([A-Z][A-Z0-9_]{2,})\s+\[L:\1\]/g, '[L:$1]')
    .replace(TOK_RE, (_, sNum, lTok, dwTok, bare) => {
      if (sNum) return `<a href="#rd-sources-card" class="rd-tok rd-tok-src" onclick="const d=document.getElementById('rd-sources-card');if(d)d.open=true;">S${sNum}</a>`;
      if (lTok) return `<span class="rd-tok rd-tok-lvl">${lTok.replace(/_/g, ' ')}</span>`;
      if (dwTok) return `<span class="rd-tok rd-tok-dw">${dwTok.replace(/_/g, ' ')}</span>`;
      return `<span class="rd-tok rd-tok-lvl">${bare.replace(/_/g, ' ')}</span>`;
    });
  const money = (v) => (v == null || isNaN(+v)) ? '—' : '$' + (+v).toFixed(2);
  const pct = (v, sign = true) => (v == null || isNaN(+v)) ? '—' : `${sign && +v > 0 ? '+' : ''}${(+v).toFixed(1)}%`;
  const num = (v, nd = 2) => (v == null || isNaN(+v)) ? '—' : (+v).toFixed(nd);
  const KIND_LABEL = { computed: 'computed', base_rate: 'base rate', model_estimate: 'model', scenario: 'scenario', verified: 'verified' };
  const kbadge = (kind) => kind && KIND_LABEL[kind] ? `<sup class="rd-kind rd-kind-${kind}">${KIND_LABEL[kind]}</sup>` : '';

  const DEC_CLASS = {
    BUY_NOW: 'rd-d-buynow', BUY_OPTIONS_NOW: 'rd-d-buynow', BUY_ON_PULLBACK: 'rd-d-pullback',
    WAIT: 'rd-d-wait', HOLD: 'rd-d-hold', TRIM: 'rd-d-wait',
    SELL_NOW: 'rd-d-sell', SELL_ON_RALLY: 'rd-d-wait', EXIT: 'rd-d-sell', SELL: 'rd-d-sell', AVOID: 'rd-d-avoid',
  };

  // Plan price-line styling: when the contract rejected the levels they are drawn
  // grey + dotted and titled REJECTED — they are context, not an order.
  function planLineStyle(rejected, color, title, style) {
    const LS = window.LightweightCharts ? window.LightweightCharts.LineStyle : { Dashed: 2, SparseDotted: 4 };
    return rejected
      ? { color: '#475569', title: `REJECTED ${title}`, style: LS.SparseDotted }
      : { color, title, style: style == null ? LS.Dashed : style };
  }

  function card(title, inner, span) {
    return `<div class="rd-card${span ? ' rd-span' : ''}"><h3>${title}</h3>${inner}</div>`;
  }

  let activeState = null;

  function etTodayStr() {
    try {
      return new Date().toLocaleDateString('en-CA', { timeZone: 'America/New_York' });
    } catch (e) {
      return new Date().toISOString().slice(0, 10);
    }
  }

  function effectiveLive(rep) {
    if (activeState && activeState.rep === rep && activeState.livePrice > 0) return activeState.livePrice;
    return +((rep.as_of || {}).live) || 0;
  }

  function computeLiveRr(rep, livePx) {
    const lv = rep.levels || {};
    const stop = +(lv.stop && lv.stop.price);
    const t1 = +(lv.target_1 && lv.target_1.price);
    if (livePx > 0 && stop > 0 && t1 > 0 && livePx !== stop) {
      const isShort = stop > t1;
      const risk = isShort ? (stop - livePx) : (livePx - stop);
      const rew = isShort ? (livePx - t1) : (t1 - livePx);
      if (risk > 0) return rew / risk;
    }
    return rep.rr ? rep.rr.at_live : null;
  }

  // ---------- 1. verdict hero ------------------------------------------------
  function freshness(rep) {
    const asof = rep.as_of || {};
    const liveNow = effectiveLive(rep);
    if (!liveNow && !asof.live) return asof.generated_at ? `<span class="rd-pill">delayed · report ${esc(String(asof.generated_at).slice(0, 16).replace('T', ' '))}</span>` : '';
    const gen = String(asof.generated_at || rep.date || '').slice(0, 10);
    const today = etTodayStr();
    if (gen === today) return `<span class="rd-pill ok">report today · ${esc(String(asof.generated_at || '').slice(11, 16) || gen)}</span>`;
    const days = Math.max(1, Math.round((new Date(today) - new Date(gen)) / 864e5));
    return `<span class="rd-pill ${days > 5 ? 'bad' : 'hot'}">report ${days}d ago (${esc(gen)}) · live feed active</span>`;
  }

  function heroKpis(rep) {
    const asof = rep.as_of || {};
    const q = rep.quant || {};
    const rs = (q.rs_spy || {})['1M'];
    const livePx = effectiveLive(rep);
    const closePx = +asof.close || 0;
    const chgVsClose = (livePx > 0 && closePx > 0) ? ((livePx - closePx) / closePx) * 100 : null;
    const liveRr = computeLiveRr(rep, livePx);
    const tiles = [];
    if (livePx > 0) {
      const cCol = chgVsClose == null ? 'var(--amber)' : (chgVsClose >= 0 ? 'var(--green)' : 'var(--rose-light)');
      tiles.push(`<div class="rd-kpi rd-kpi-live"><div class="k">⚡ Live Stock Price</div>
        <div class="v" style="color:var(--amber);">${money(livePx)}</div>
        <div class="s" style="color:${cCol};">${chgVsClose != null ? `${pct(chgVsClose)} vs ${esc(asof.close_date || 'close')}` : 'real-time quote'}</div></div>`);
    }
    tiles.push(`<div class="rd-kpi"><div class="k">Report Close</div>
      <div class="v">${money(asof.close)}${kbadge('verified')}</div>
      <div class="s">${esc(asof.close_date || rep.date || '')}</div></div>`);
    if (liveRr != null || (rep.rr && rep.rr.at_entry != null)) {
      tiles.push(`<div class="rd-kpi"><div class="k">R:R (Live / Entry)</div>
        <div class="v">${liveRr != null ? num(liveRr) + 'R' : '—'}${rep.rr && rep.rr.at_entry != null ? ` <span style="font-size:11.5px;color:var(--text-muted)">/ ${num(rep.rr.at_entry)}R</span>` : ''}${kbadge('computed')}</div>
        <div class="s">${rep.rr && rep.rr.at_market != null ? `close ${num(rep.rr.at_market)}R` : 'to T1 vs Stop'}</div></div>`);
    }
    if (rs != null || q.vix != null) {
      tiles.push(`<div class="rd-kpi"><div class="k">1M Relative Strength</div>
        <div class="v" style="color:${(rs || 0) >= 0 ? '#34d399' : '#fb7185'}">${rs != null ? String(pct(rs)).replace('%','') + 'pp' : '—'}${kbadge('computed')}</div>
        <div class="s">vs SPY${q.vix != null ? ` · VIX ${q.vix}` : ''}</div></div>`);
    }
    return tiles.join('');
  }

  function dualLensCard(rep) {
    const dl = rep.dual_lens;
    if (!dl || (!dl.with_position && !dl.without_position)) return '';
    const h = (t) => String(t == null ? '' : t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const wp = dl.with_position || {};
    const sa = dl.without_position || {};
    const trChips = (sa.tranches || []).map(tr =>
      `<span class="rd-pill ok">L${tr.n} ${h(tr.type)} ${tr.shares}sh @ ${money(tr.price)} (${tr.rr_at_fill}R)</span>`
    ).join('');
    const acctChips = (wp.accounts || []).map(a =>
      `<span class="rd-pill">${h(a.account)}: <b>${a.shares} sh</b> @ ${money(a.avg_cost)}${a.shares_to_next_cc_lot <= 40 ? ` · +${a.shares_to_next_cc_lot}sh → ${a.next_cc_lot_target} (${a.next_cc_lot_target / 100} CC lots)` : ''}</span>`
    ).join('');
    return `<div id="rd-dual-lens" class="rd-cols" style="margin-bottom:4px;">
      <div class="rd-cmp-box ${wp.held ? 'rd-cmp-bull' : ''}">
        <div class="rd-cmp-head"><span>💼 Lane 1 · Based on Shares You Hold${wp.is_core_compounder ? ' (Core Compounder)' : ''}</span>
          <span class="rd-pill ${wp.held ? 'ok' : ''}">${h(wp.verdict || 'NO POSITION')}</span></div>
        <div class="rd-note">${fmtTokens(h(wp.summary || ''))}</div>
        ${wp.covered_call_ticket ? `<div class="rd-note" style="margin-top:6px;font-family:var(--font-mono);color:var(--cyan);"><b>Covered Call (${wp.cc_ticket_lots || wp.deliverable_cc_lots || 1}x):</b> ${h(wp.covered_call_ticket)}</div>` : ''}
        ${wp.weekly_covered_call_ticket ? `<div class="rd-note" style="margin-top:4px;font-family:var(--font-mono);color:var(--emerald);"><b>Weekly Theta Scalp (${wp.cc_ticket_lots || wp.deliverable_cc_lots || 1}x):</b> ${h(wp.weekly_covered_call_ticket)}</div>` : ''}
        ${acctChips ? `<div class="rd-pills" style="margin-top:6px;">${acctChips}</div>` : ''}
      </div>
      <div class="rd-cmp-box rd-cmp-cyan">
        <div class="rd-cmp-head"><span>🎯 Lane 2 · Standalone (Ignores Existing Position)</span>
          <span class="rd-pill">${h(sa.verdict || '—')}</span></div>
        <div class="rd-note">${fmtTokens(h(sa.summary || ''))}</div>
        ${(sa.entry_zone_low && sa.stop && sa.target_1) ? `<div class="rd-note" style="margin-top:6px;font-family:var(--font-mono);">Zone <b>${money(sa.entry_zone_low)}–${money(sa.entry_zone_high)}</b> · Stop <b style="color:var(--rose-light);">${money(sa.stop)}</b> · T1 <b style="color:var(--green);">${money(sa.target_1)}</b>${sa.target_2 ? ` · T2 <b style="color:var(--green);">${money(sa.target_2)}</b>` : ''}</div>` : ''}
        ${trChips ? `<div class="rd-pills" style="margin-top:6px;">${trChips}</div>` : ''}
      </div>
    </div>`;
  }

  function exEarningsCard(rep) {
    const unesc = (t) => String(t == null ? '' : t).replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
    const xe = rep.ex_earnings;
    if ((!xe || !xe.verdict) && rep.ex_earnings_unavailable) {
      return `<div class="rd-cmp-box rd-cmp-cyan" style="margin-bottom:4px;">
        <div class="rd-cmp-head"><span>⚖️ Ex-earnings lane · what happens once there is no print</span><span class="rd-pill">UNAVAILABLE</span></div>
        <div class="rd-note" style="margin-top:6px;color:var(--text-muted);">No bindable no-earnings plan: ${fmtTokens(unesc(rep.ex_earnings_unavailable))}</div>
      </div>`;
    }
    if (!xe || !xe.verdict) return '';
    const h = (t) => String(t == null ? '' : t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const lv = xe.levels || {};
    const px = (k) => (lv[k] || {}).price;
    const active = xe.now_active === true;
    const lvlBits = [];
    if (px('entry_low') && px('entry_high')) lvlBits.push(`Zone <b>${money(px('entry_low'))}–${money(px('entry_high'))}</b>`);
    else if (px('trigger')) lvlBits.push(`Breakout trigger <b>${money(px('trigger'))}</b>`);
    if (px('stop')) lvlBits.push(`Stop <b style="color:var(--rose-light);">${money(px('stop'))}</b>`);
    if (px('target_1')) lvlBits.push(`T1 <b style="color:var(--green);">${money(px('target_1'))}</b>`);
    if (px('target_2')) lvlBits.push(`T2 <b style="color:var(--green);">${money(px('target_2'))}</b>`);
    if (xe.rr_at_entry != null) lvlBits.push(`R:R <b>${num(xe.rr_at_entry)}</b> at the entry`);
    return `<div class="rd-cmp-box ${active ? 'rd-cmp-bull' : 'rd-cmp-cyan'}" style="margin-bottom:4px;">
      <div class="rd-cmp-head"><span>⚖️ Ex-earnings lane · what happens once there is no print</span>
        <span class="rd-pill ${active ? 'ok' : ''}">${h(xe.verdict)}${active ? ' · NOW ACTIVE — print is done' : ''}</span></div>
      ${lvlBits.length ? `<div class="rd-note" style="margin-top:6px;font-family:var(--font-mono);">${lvlBits.join(' · ')}</div>` : ''}
      ${xe.read ? `<div class="rd-note" style="margin-top:6px;">${fmtTokens(unesc(xe.read))}</div>` : ''}
      ${active
        ? `<div class="rd-note" style="margin-top:6px;color:var(--text-muted);"><em>Levels are pre-print geometry as of the report close — the gap has already moved the tape. Re-run research for post-print levels before acting.</em></div>`
        : `<div class="rd-note" style="margin-top:6px;color:var(--text-muted);"><em>Counterfactual: the plan the veto is hiding. Brokers position for the print — this is the tape once that positioning unwinds.</em></div>`}
    </div>`;
  }

  function thesisCard(rep) {
    const items = rep.thesis || [];
    const em = rep.earnings || {};
    const rawStance = String(em.stance || '').trim().toUpperCase();
    const hasStance = Boolean(rawStance && rawStance !== 'NONE');
    const hasEarnNote = Boolean(hasStance || em.rationale);
    if (!items.length && !hasEarnNote) return '';
    const stanceLbl = hasStance ? rawStance.replace(/_/g, ' ').toLowerCase() : '';
    const earnBody = hasStance
      ? `<b>${esc(stanceLbl)}</b>${em.rationale ? ` — ${fmtTokens(em.rationale)}` : ''}`
      : fmtTokens(em.rationale || '');
    return card('Core thesis & earnings stance', `
      ${items.length ? `<ul class="rd-list">${items.map(t => `<li>${fmtTokens(t)}</li>`).join('')}</ul>` : ''}
      ${hasEarnNote ? `<div class="rd-callout" style="margin-top:8px;border-left:3px solid var(--amber, #f59e0b);"><b style="color:var(--amber, #f59e0b)">Earnings${em.date ? ' ' + esc(em.date) : ''}${em.days != null ? ` (${esc(String(em.days))} trading days)` : ''}:</b> ${earnBody}</div>` : ''}`, true);
  }

  function hero(rep) {
    const d = rep.decision || {};
    const rejected = rep.audit && rep.audit.checks_passed === false;
    const cls = DEC_CLASS[d.code] || 'rd-d-avoid';
    const why = (d.why || []).slice(0, 3).map(w => `<li>${fmtTokens(w)}</li>`).join('');
    const asof = rep.as_of || {};
    const st = rep.style || {};
    const pills = [
      freshness(rep),
      d.code ? `<span class="rd-pill">${esc(d.code)}</span>` : '',
      rep.veto && rep.veto !== 'NONE' ? `<span class="rd-pill bad">veto ${esc(rep.veto)}</span>` : '',
      st.best_fit ? `<span class="rd-pill ok">style ${esc(String(st.best_fit).replace(/_/g, ' '))}</span>` : '',
      rep.horizon_1m_conflict ? `<span class="rd-pill hot" title="The writer's own 1M horizon reads UNFAVORABLE on this long swing entry. Non-blocking warning — measured cohort (VICR, ORCL, SWKS, ALNY) stopped out at -1R.">1M UNFAV</span>` : '',
      rep.position ? `<span class="rd-pill hot">position open</span>` : '',
      asof.bar_forming ? `<span class="rd-pill hot">bar forming</span>` : '',
    ].filter(Boolean).join('');
    return card('Decision Summary', `
      ${rejected ? '<div class="rd-rejected">LEVELS REJECTED — any levels shown are context, not an order.</div>' : ''}
      <div class="rd-hero">
        <div class="rd-verdict ${cls}">
          <div class="rd-label">${esc(d.label || 'NO DATA')}</div>
          <div class="rd-sub">${kbadge('computed')} ${esc(rep.date || '')}</div>
        </div>
        <div class="rd-hero-main">
          ${why ? `<ul class="rd-why">${why}</ul>` : ''}
          ${rep.veto_fact ? `<div class="rd-note" style="margin-top:6px;">${fmtTokens(rep.veto_fact)}</div>` : ''}
          ${st.reason ? `<div class="rd-note" style="margin-top:4px;"><em>Style:</em> ${fmtTokens(st.reason)}</div>` : ''}
          <div class="rd-pills" id="rd-hero-pills">${pills}</div>
        </div>
        <div class="rd-kpis" id="rd-hero-kpis">${heroKpis(rep)}</div>
      </div>`);
  }

  // ---------- 2. price chart -------------------------------------------------
  function sma(closes, n) {
    const out = [];
    let s = 0;
    for (let i = 0; i < closes.length; i++) {
      s += closes[i];
      if (i >= n) s -= closes[i - n];
      out.push(i >= n - 1 ? s / n : null);
    }
    return out;
  }

  function filteredContextLevels(rep, ref) {
    return Object.entries(rep.context_levels || {})
      .filter(([name, v]) => v && typeof v.price === 'number' && !/^(E?MA\d+)$/i.test(name))
      .sort((a, b) => Math.abs(a[1].price - ref) - Math.abs(b[1].price - ref))
      .slice(0, 4);
  }

  function liveChipInner(rep) {
    const livePx = effectiveLive(rep);
    if (!(livePx > 0)) return '<span>⏳ awaiting live quote…</span>';
    const closePx = +((rep.as_of || {}).close) || 0;
    const chg = closePx > 0 ? ((livePx - closePx) / closePx) * 100 : null;
    const chgCol = chg == null ? '#fbbf24' : (chg >= 0 ? '#34d399' : '#fb7185');
    return `<span class="rd-live-dot"></span><span>LIVE ${money(livePx)}</span>${chg != null ? `<span style="color:${chgCol};">${pct(chg)}</span>` : ''}`;
  }

  function drawChart(el, rep, allBars, nBars = 126, showCtx = false) {
    if (!el || !window.LightweightCharts) return null;
    if (!allBars || !allBars.length) {
      el.innerHTML = '<div class="rd-note" style="padding:18px; color:var(--text-muted, #94a3b8); display:flex; align-items:center; gap:8px;"><span>⏳</span> Loading price candles…</div>';
      return null;
    }
    if (el._rd_chart) {
      try { el._rd_chart.remove(); } catch (e) {}
      el._rd_chart = null;
      el._rd_live_line = null;
    }
    el.innerHTML = '';
    const isDark = document.documentElement.getAttribute('data-theme') !== 'light';
    const chartH = el.clientHeight || 390;
    const chart = window.LightweightCharts.createChart(el, {
      width: el.clientWidth || 880, height: chartH,
      layout: { background: { type: 'solid', color: isDark ? '#0c1220' : '#fff' },
                textColor: isDark ? '#94a3b8' : '#334155' },
      grid: { vertLines: { color: 'rgba(51,72,102,0.22)' }, horzLines: { color: 'rgba(51,72,102,0.22)' } },
      crosshair: { mode: window.LightweightCharts.CrosshairMode ? window.LightweightCharts.CrosshairMode.Normal : 1 },
      timeScale: { borderColor: '#334866' },
      rightPriceScale: { borderColor: '#334866', scaleMargins: { top: 0.11, bottom: 0.15 } },
    });
    el._rd_chart = chart;

    if (!el._rd_ro && window.ResizeObserver) {
      el._rd_ro = new ResizeObserver(entries => {
        for (const entry of entries) {
          if (entry.contentRect.width && el._rd_chart) {
            try { el._rd_chart.applyOptions({ width: entry.contentRect.width }); } catch (e) {}
          }
        }
      });
      el._rd_ro.observe(el);
    }
    if (!el._rd_theme_mo && window.MutationObserver) {
      el._rd_theme_mo = new MutationObserver(() => {
        if (!el._rd_chart) return;
        const dark = document.documentElement.getAttribute('data-theme') !== 'light';
        try {
          el._rd_chart.applyOptions({
            layout: { background: { type: 'solid', color: dark ? '#0c1220' : '#fff' },
                      textColor: dark ? '#94a3b8' : '#334155' },
          });
        } catch (e) {}
      });
      el._rd_theme_mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    }

    const visibleBars = (nBars && nBars > 0) ? allBars.slice(-nBars) : allBars;
    const startIndex = allBars.length - visibleBars.length;
    const lv = rep.levels || {};
    const closes = visibleBars.map(b => b.close);
    const barMin = Math.min(...visibleBars.map(b => b.low));
    const barMax = Math.max(...visibleBars.map(b => b.high));
    const livePx = effectiveLive(rep);
    const ref = livePx || ((rep.as_of || {}).close) || closes[closes.length - 1];
    const ctxEntries = showCtx ? filteredContextLevels(rep, ref) : [];
    const plottedPrices = [
      livePx || null,
      (lv.entry_low || {}).price, (lv.entry_high || {}).price, (lv.trigger || {}).price,
      (lv.stop || {}).price, (lv.target_1 || {}).price, (lv.target_2 || {}).price,
      ...ctxEntries.map(([, v]) => v.price),
    ].filter(p => typeof p === 'number' && p > 0 && p >= barMin * 0.62 && p <= barMax * 1.48);

    const ser = chart.addCandlestickSeries({
      upColor: '#10b981', downColor: '#f43f5e',
      borderUpColor: '#10b981', borderDownColor: '#f43f5e',
      wickUpColor: '#10b981', wickDownColor: '#f43f5e',
      lastValueVisible: !(livePx > 0),
      priceLineVisible: !(livePx > 0),
      autoscaleInfoProvider: orig => {
        const res = orig();
        if (!res || !res.priceRange || !plottedPrices.length) return res;
        return {
          ...res,
          priceRange: {
            minValue: Math.min(res.priceRange.minValue, ...plottedPrices),
            maxValue: Math.max(res.priceRange.maxValue, ...plottedPrices),
          },
        };
      },
    });
    ser.setData(visibleBars);

    // Compute moving averages over all historical bars so MA50 and MA200 are continuous even on 3M/6M views
    const allCloses = allBars.map(b => b.close);
    const maByTime = {};
    [[20, '#22d3ee'], [50, '#fbbf24'], [200, '#a78bfa']].forEach(([n, color]) => {
      const fullMa = sma(allCloses, n);
      const line = chart.addLineSeries({ color, lineWidth: 1.4, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
      const lineData = [];
      for (let i = 0; i < visibleBars.length; i++) {
        const val = fullMa[startIndex + i];
        if (val != null) {
          const t = visibleBars[i].time;
          lineData.push({ time: t, value: val });
          (maByTime[t] = maByTime[t] || {})[n] = val;
        }
      }
      line.setData(lineData);
    });

    // Interactive OHLC + MA crosshair readout (defaults to latest bar)
    const readoutEl = el.parentElement && el.parentElement.querySelector('#rd-ohlc-readout');
    const barByTime = Object.fromEntries(visibleBars.map(b => [b.time, b]));
    const fmtReadout = (b) => {
      if (!b || !readoutEl) return;
      const m = maByTime[b.time] || {};
      const up = b.close >= b.open;
      readoutEl.innerHTML = `<span style="color:var(--text-main);font-weight:700;">${esc(b.time)}</span>`
        + ` · O <b>${num(b.open)}</b> H <b>${num(b.high)}</b> L <b>${num(b.low)}</b> C <b style="color:${up ? '#34d399' : '#fb7185'}">${num(b.close)}</b>`
        + (m[20] != null ? ` · <span style="color:#22d3ee">MA20 $${num(m[20])}</span>` : '')
        + (m[50] != null ? ` <span style="color:#fbbf24">MA50 $${num(m[50])}</span>` : '')
        + (m[200] != null ? ` <span style="color:#a78bfa">MA200 $${num(m[200])}</span>` : '');
    };
    fmtReadout(visibleBars[visibleBars.length - 1]);
    chart.subscribeCrosshairMove(param => {
      const t = param && param.time ? String(param.time) : null;
      fmtReadout((t && barByTime[t]) || visibleBars[visibleBars.length - 1]);
    });

    const rejected = rep.audit && rep.audit.checks_passed === false;
    const mk = (price, color, title, style) => {
      if (!price) return;
      const s = planLineStyle(rejected, color, title, style);
      ser.createPriceLine({ price, color: s.color, lineWidth: 1, lineStyle: s.style,
                            axisLabelVisible: true, title: s.title });
    };
    mk((lv.entry_low || {}).price, '#06b6d4', 'ZONE LOW');
    mk((lv.entry_high || {}).price, '#06b6d4', 'ZONE HIGH');
    mk((lv.trigger || {}).price, '#fbbf24', 'TRIGGER');
    mk((lv.stop || {}).price, '#f43f5e', 'STOP');
    mk((lv.target_1 || {}).price, '#10b981', 'T1');
    mk((lv.target_2 || {}).price, '#34d399', 'T2');
    ctxEntries.forEach(([name, v]) => {
      const c = name.startsWith('KEY_SUPPORT') || name.endsWith('SUPPORT') || name === 'VP_VAL' ? '#64748b' : '#8b5cf6';
      const ls = window.LightweightCharts?.LineStyle?.SparseDotted ?? 4;
      mk(v.price, c, String(v.label || name.replace(/_/g, ' ')).toUpperCase(), ls);
    });

    // Live Stock Price Line — drawn last so its gold axis badge stays prominent on top
    if (livePx > 0) {
      const LS = window.LightweightCharts?.LineStyle || { Dashed: 2 };
      el._rd_live_line = ser.createPriceLine({
        price: livePx,
        color: '#f59e0b',
        lineWidth: 2,
        lineStyle: LS.Dashed ?? 2,
        axisLabelVisible: true,
        title: `LIVE $${livePx.toFixed(2)}`,
      });
    }
    el._rd_ser = ser;

    const ed = (rep.earnings || {}).date;
    if (ed) {
      const bar = visibleBars.find(b => b.time >= ed);
      if (bar) {
        ser.setMarkers([{ time: bar.time, position: 'belowBar', color: '#f59e0b', shape: 'circle', text: 'E' }]);
      }
      const note = el.parentElement && el.parentElement.querySelector('.rd-earnings-note');
      if (note) {
        note.innerHTML = `<span class="rd-pill hot">earnings ${esc(ed)}${rep.earnings.median_move != null ? ` · med move ±${rep.earnings.median_move}%` : ''}${bar ? '' : ' (off chart)'}</span>`;
        note.style.display = '';
      }
    }
    chart.timeScale().setVisibleLogicalRange({
      from: -2,
      to: visibleBars.length + Math.max(10, Math.round(visibleBars.length * 0.14)),
    });
    return chart;
  }

  function chartCard(rep, showCtx) {
    const ranges = [['3M', 63], ['6M', 126], ['1Y', 252], ['2Y', 504], ['ALL', 2000]];
    const btns = ranges.map(([t], i) => `<button class="rd-range${i === 1 ? ' on' : ''}" data-n="${ranges[i][1]}">${t}</button>`).join('');
    const ctxCount = filteredContextLevels(rep, effectiveLive(rep) || (rep.as_of || {}).close || 0).length;
    const ctxBtn = ctxCount ? `<button class="rd-ctx-toggle${showCtx ? ' on' : ''}" id="rd-ctx-toggle" title="Show/hide secondary support, resistance &amp; AVWAP context lines">+ Context (${ctxCount})</button>` : '';
    const en = (rep.earnings || {});
    const off = en.date ? `<div class="rd-earnings-note" style="display:none;"></div>` : '';
    return `<div class="rd-card"><h3>Price · MAs · plan & context levels ${kbadge('computed')}</h3>
      <div class="rd-chart-bar">
        <div class="rd-ranges">${btns}${ctxBtn}</div>
        <div class="rd-chart-hud">
          <span class="rd-live-chip" id="rd-live-chip">${liveChipInner(rep)}</span>
        </div>
      </div>
      <div class="rd-ohlc-readout" id="rd-ohlc-readout"></div>
      <div class="rd-chart" id="rd-chart"></div>${off}</div>`;
  }

  // ---------- 3. scenario range bar (one price axis) --------------------------
  function scenarioBar(rep, span = false) {
    const bbb = rep.scenarios_bbb || [];
    if (!bbb.length) return '';
    const asof = rep.as_of || {};
    const ref = effectiveLive(rep) || asof.close;
    const pts = bbb.map(s => ({ c: s.case, p: +s.price, s }));
    if (ref) pts.push({ c: 'PRICE', p: +ref });
    const lo = Math.min(...pts.map(x => x.p)), hi = Math.max(...pts.map(x => x.p));
    const pad = (hi - lo) * 0.12 || hi * 0.02 || 1;
    const X = (v) => 70 + ((v - (lo - pad)) / ((hi + pad) - (lo - pad))) * 860;
    const COL = { BULL: '#34d399', BASE: '#94a3b8', BEAR: '#fb7185', PRICE: '#fbbf24' };
    let lastTopX = -999, topBand = 0;
    const nodes = pts.sort((a, b) => a.p - b.p).map(x => {
      const xp = X(x.p);
      const odds = x.s && x.s.odds && x.s.odds.pct != null ? `touch ${x.s.odds.pct}% (n=${x.s.odds.n})` : (x.s ? esc(x.s.odds || '—') : '');
      const title = x.s ? `${x.s.case} ${money(x.s.price)} ${pct(x.s.pct_from_ref)} by ${x.s.by || ''} · odds ${x.s.odds && x.s.odds.pct != null ? x.s.odds.pct + '%' : 'n/a'}\nDrivers: ${stripTokens((x.s.drivers || []).join('; '))}\nAssumptions: ${stripTokens((x.s.assumptions || []).join('; '))}` : `live price ${money(x.p)}`;
      if (x.c === 'PRICE') {
        return `<g><title>${atq(title)}</title>
          <line x1="${xp}" y1="102" x2="${xp}" y2="124" stroke="${COL.PRICE}" stroke-width="2"/>
          <circle cx="${xp}" cy="124" r="6" fill="${COL.PRICE}"/>
          <text x="${xp}" y="144" text-anchor="middle" fill="var(--amber, #d97706)" font-size="12.5" font-weight="800">LIVE</text>
          <text x="${xp}" y="160" text-anchor="middle" fill="var(--amber, #d97706)" font-size="11" font-family="JetBrains Mono,monospace">${money(x.p)}</text>
        </g>`;
      }
      topBand = (xp - lastTopX < 135) ? (1 - topBand) : 0;
      lastTopX = xp;
      const dotY = topBand ? 54 : 78;
      const baseTextY = topBand ? 14 : 38;
      const movePct = ref > 0 ? ((x.p - ref) / ref) * 100 : x.s.pct_from_ref;
      return `<g><title>${atq(title)}</title>
        <line x1="${xp}" y1="${dotY}" x2="${xp}" y2="102" stroke="${COL[x.c]}" stroke-width="2"/>
        <circle cx="${xp}" cy="${dotY}" r="6" fill="${COL[x.c]}"/>
        <text x="${xp}" y="${baseTextY}" text-anchor="middle" fill="${COL[x.c]}" font-size="12.5" font-weight="800">${x.c}</text>
        <text x="${xp}" y="${baseTextY + 14}" text-anchor="middle" fill="#94a3b8" font-size="11" font-family="JetBrains Mono,monospace">${money(x.p)} ${pct(movePct)}</text>
        <text x="${xp}" y="${baseTextY + 27}" text-anchor="middle" fill="#64748b" font-size="10">${atq(odds)}</text>
      </g>`;
    }).join('');
    return `<div id="rd-scen-wrap">${card('Scenarios — one axis, bear → bull ' + kbadge('base_rate'), `
      <svg viewBox="0 0 1000 170" class="rd-svg">
        <line x1="40" y1="102" x2="960" y2="102" stroke="#334866" stroke-width="1" stroke-dasharray="4 4"/>${nodes}
      </svg>
      <div class="rd-scen-meta">Price axis ${money(lo - pad)} – ${money(hi + pad)} · markers: ${kbadge('computed')} price/% move · ${kbadge('base_rate')} empirical touch odds, each measured alone (they overlap, not a 100% split) · drivers & assumptions on hover are ${kbadge('scenario')} writer narrative</div>`, span)}</div>`;
  }

  // ---------- 4. horizon matrix ----------------------------------------------
  function horizons(rep) {
    const hz = rep.horizons || {};
    const keys = ['1W', '1M', '3M', '6M', '1Y', 'MULTI_YEAR'];
    const cells = keys.map(k => {
      const v = hz[k] || {};
      const b = v.base || {};
      const st = v.stance || 'NOT_ASSESSED';
      let whisk = '<div class="rd-whisk"></div>';
      if (b.p10 != null && b.p90 != null && b.p10 !== b.p90) {
        const L = 4, W = 92;
        const P = b.p50 != null ? L + W * Math.max(0, Math.min(1, (b.p50 - b.p10) / (b.p90 - b.p10))) : L;
        whisk = `<div class="rd-whisk"><div class="rd-whisk-range" style="left:${L}%;width:${W}%"></div>
          <div class="rd-whisk-p50" style="left:${P}%"></div></div>`;
      }
      return `<div class="rd-hz">
        <div style="display:flex;justify-content:space-between;align-items:baseline;gap:6px;">
          <div class="rd-hz-k">${k.replace(/_/g, ' ')}</div>
          <div class="rd-stance rd-stance-${esc(st)}">${esc(st)}</div>
        </div>
        ${whisk}
        <div class="rd-hz-rate">${b.p50 != null ? `${pct(b.p10)} / ${pct(b.p50)} / ${pct(b.p90)} (n=${b.n}) ${kbadge('base_rate')}` : '—'}</div>
        <div class="rd-hz-why">${fmtTokens(v.why || '')}</div>
      </div>`;
    }).join('');
    const scopeChip = `<span class="rd-pill" style="float:right;font-weight:700;text-transform:none;letter-spacing:0;">INTRADAY: OUT OF SCOPE — daily/weekly setups only</span>`;
    return card('Horizon matrix — empirical base rates ' + scopeChip, `<div class="rd-hz-grid">${cells}</div>`, true);
  }

  // ---------- 5. catalyst timeline --------------------------------------------
  function catalystTimeline(rep) {
    const cats = (rep.catalysts || []).slice().sort((a, b) => (a.date < b.date ? -1 : 1));
    const em = rep.earnings || {};
    if (!cats.length && !em.date) return '';
    const start = (rep.date && /^\d{4}-\d{2}-\d{2}$/.test(rep.date)) ? rep.date : new Date().toISOString().slice(0, 10);
    const end = new Date(new Date(start).getTime() + 183 * 864e5).toISOString().slice(0, 10);
    const X = (d) => 75 + Math.max(0, Math.min(1, (new Date(d) - new Date(start)) / (new Date(end) - new Date(start)))) * 850;
    // 4 non-overlapping vertical label lanes (2 above axis y=80, 2 below) so clustered dates never collide
    const lanes = [
      { y2: 56, ty: 40, ey: 53 },   // near-above
      { y2: 104, ty: 108, ey: 121 }, // near-below
      { y2: 26, ty: 12, ey: 25 },    // far-above
      { y2: 132, ty: 136, ey: 149 }, // far-below
    ];
    const lastX = [-999, -999, -999, -999];
    const pickLane = (xp) => {
      for (let k = 0; k < lanes.length; k++) {
        if (xp - lastX[k] >= 125) { lastX[k] = xp; return lanes[k]; }
      }
      let best = 0;
      for (let k = 1; k < lanes.length; k++) if (lastX[k] < lastX[best]) best = k;
      lastX[best] = xp;
      return lanes[best];
    };
    const items = cats.map(c => {
      const xp = X(c.date);
      const ln = pickLane(xp);
      return `
      <g><title>${atq(`${stripTokens(c.event)}\nif good: ${stripTokens(c.if_good || '')}\nif bad: ${stripTokens(c.if_bad || '')}`)}</title>
        <line x1="${xp}" y1="80" x2="${xp}" y2="${ln.y2}" stroke="#22d3ee" stroke-width="1.4" stroke-opacity="0.7"/>
        <circle cx="${xp}" cy="80" r="4.5" fill="#22d3ee"/>
        <text x="${xp}" y="${ln.ty}" text-anchor="middle" fill="#22d3ee" font-size="10.5" font-family="JetBrains Mono,monospace">${esc(c.date).slice(5)}</text>
        <text x="${xp}" y="${ln.ey}" text-anchor="middle" fill="#94a3b8" font-size="9.5">${atq(stripTokens(String(c.event || '')).slice(0, 18))}</text>
      </g>`;
    }).join('');
    let earn = '';
    if (em.date) {
      const ex = X(em.date);
      const eln = pickLane(ex);
      earn = `
      <g><title>${atq(`Earnings ${em.date}${em.median_move != null ? ` · median 1d |move| ${em.median_move}%` : ''}`)}</title>
        <line x1="${ex}" y1="80" x2="${ex}" y2="${eln.y2}" stroke="#f59e0b" stroke-width="1.5"/>
        <rect x="${ex - 5}" y="75" width="10" height="10" fill="#f59e0b" transform="rotate(45 ${ex} 80)"/>
        <text x="${ex}" y="${eln.ty}" text-anchor="middle" fill="#f59e0b" font-size="10" font-weight="800">EARNINGS${em.median_move != null ? ` ±${em.median_move}%` : ''}</text>
        <text x="${ex}" y="${eln.ey}" text-anchor="middle" fill="#fbbf24" font-size="9.5" font-family="JetBrains Mono,monospace">${esc(em.date).slice(5)}</text>
      </g>`;
    }
    return card('Catalyst timeline — next 6 months', `
      <svg viewBox="0 0 1000 156" class="rd-svg">
        <line x1="40" y1="80" x2="960" y2="80" stroke="#334866" stroke-width="1"/>
        <text x="40" y="94" fill="#64748b" font-size="9.5">${esc(start).slice(5)}</text>
        <text x="960" y="94" text-anchor="end" fill="#64748b" font-size="9.5">+6M</text>
        ${items}${earn}
      </svg>`, true);
  }

  // ---------- 6. risk panel ----------------------------------------------------
  function drawdownSvg(bars) {
    if (!bars.length) return '';
    let peak = -Infinity;
    const pts = bars.map(b => { peak = Math.max(peak, b.close); return peak > 0 ? 100 * (b.close / peak - 1) : 0; });
    const min = Math.min(...pts, -5);
    const X = (i) => 14 + (i / Math.max(1, bars.length - 1)) * 472;
    const Y = (v) => 18 + (v / min) * 86;
    const path = pts.map((v, i) => `${i ? 'L' : 'M'}${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(' ');
    return `<svg viewBox="0 0 500 116" class="rd-svg">
      <path d="${path} L486,${Y(0)} L14,${Y(0)} Z" fill="rgba(244,63,94,0.18)"/>
      <path d="${path}" fill="none" stroke="#fb7185" stroke-width="1.4"/>
      <text x="14" y="12" fill="#64748b" font-size="9.5">underwater % from peak · worst <tspan fill="#fb7185" font-weight="700">${num(min, 1)}%</tspan></text>
    </svg>`;
  }

  function earningsHist(rep) {
    const evs = ((rep.quant || {}).earnings_moves || []);
    if (evs.length < 3) return '';
    const max = Math.max(...evs.map(e => e.pct), 1);
    const w = 450 / evs.length;
    const bars = evs.map((e, i) => `<g><title>${atq(`${e.date}: |${e.pct}%|`)}</title>
      <rect x="${24 + i * w}" y="${80 - (e.pct / max) * 66}" width="${Math.max(3, w - 5)}" height="${(e.pct / max) * 66}" fill="#8b5cf6" opacity="0.8"/></g>`).join('');
    return `<div class="rd-note" style="margin-top:10px;"><b>Earnings 1-day |reaction| history</b> ${kbadge('base_rate')}
      <svg viewBox="0 0 500 88" class="rd-svg">${bars}
      <line x1="20" y1="80" x2="478" y2="80" stroke="#334866" stroke-width="1"/></svg></div>`;
  }

  function riskPanel(rep, bars) {
    const q = rep.quant || {};
    const lv = rep.levels || {};
    const isShort = String(rep.side || (rep.plan || {}).side || '').toUpperCase() === 'SHORT';
    // Stop width measured from worst-case fill (entry_low for LONG, entry_high for SHORT) — same as the gate.
    const entryRef = isShort ? (lv.entry_high || lv.entry_low || lv.trigger) : (lv.entry_low || lv.entry_high || lv.trigger);
    const stopW = lv.stop && entryRef && q.atr14 ? (Math.abs(entryRef.price - lv.stop.price) / q.atr14) : null;
    const chips = [
      ['HV20 / HV60', q.hv20 != null ? `${q.hv20}%${q.hv60 != null ? ' / ' + q.hv60 + '%' : ''}` : null, 'annualized'],
      ['Beta / corr', q.beta != null ? `${q.beta} / ${q.corr_spy}` : null, '1y daily vs SPY'],
      ['Stop width', stopW != null ? `${stopW.toFixed(1)} ATR` : null, `${isShort ? 'entry high' : 'entry low'} → stop`],
      ['Max DD 1y', q.max_dd_1y != null ? `<span class="rd-neg-num">${q.max_dd_1y}%</span>` : null, q.dd_from_52w != null ? `now ${q.dd_from_52w}% off 52w` : ''],
      ['$ vol 20d', q.dollar_vol_20d != null ? '$' + (q.dollar_vol_20d / 1e6).toFixed(0) + 'M' : null, 'avg daily'],
      ['Earnings move', q.earnings_move_median != null ? '±' + q.earnings_move_median + '%' : null, 'median 1d |reaction|'],
    ].filter(c => c[1] != null).map(([k, v, s]) =>
      `<div class="rd-stat"><div class="k">${k}</div><div class="v">${v}${kbadge('computed')}</div><div class="s">${s}</div></div>`).join('');
    const inv = (lv.stop || {}).price;
    const invDir = isShort ? 'above' : 'below';
    return card('Risk & Volatility Profile', `
      <div id="rd-dd">${drawdownSvg(bars)}</div>
      <div class="rd-stats" style="margin-top:10px;">${chips}</div>
      ${earningsHist(rep)}
      ${inv ? `<div class="rd-callout rd-callout-bear" style="margin-top:10px;"><b style="color:var(--rose-light)">Invalidation:</b> daily close ${invDir} <b>${money(inv)}</b>${kbadge('computed')}</div>` : ''}
      ${rep.wrong_if ? `<div class="rd-callout rd-callout-bear" style="margin-top:6px;"><b style="color:var(--rose-light)">This thesis is wrong if:</b> ${fmtTokens(rep.wrong_if)}</div>` : ''}`);
  }

  // ---------- 7-8. fundamentals + market context -------------------------------
  function fundamentals(rep) {
    const items = (rep.fundamentals || []);
    if (!items.length) return '';
    return card('Fundamentals — grounded, cited', `<div class="rd-cmp-box rd-cmp-cyan" style="border:none;padding:0;background:transparent;">
      <ul class="rd-list rd-list-cyan">${items.map(t => `<li>${fmtTokens(t)}</li>`).join('')}</ul></div>`);
  }

  function rsBar(v, label, ref) {
    if (v == null) return '';
    const w = Math.min(48, Math.abs(v) / 2);
    const pos = v >= 0;
    const vCls = pos ? 'rd-pos-num' : 'rd-neg-num';
    return `<div class="rd-rs-row"><span class="rd-rs-k">${label}</span>
      <div class="rd-rs-track"><div class="rd-rs-bar ${pos ? 'pos' : 'neg'}" style="${pos ? 'left:50%' : `left:${50 - w}%`};width:${Math.max(1.5, w)}%"></div></div>
      <span class="num"><span class="${vCls}">${String(pct(v)).replace("%","")}pp</span>${ref ? ` <span class="rd-scen-meta">vs ${ref}</span>` : ''}</span></div>`;
  }

  function marketContext(rep) {
    const q = rep.quant || {};
    const rs = q.rs_spy || {}, rs2 = q.rs_sector || {};
    const reg = q.spy_regime || {};
    const rows = ['1M', '3M', '6M', '12M'].map(k => rsBar(rs[k], `RS ${k}`, 'SPY') + rsBar(rs2[k], '', q.sector_etf)).join('');
    const PHASE_LABEL = { BULL_UPTREND: 'Bull uptrend', REBOUND_RECOVERY: 'Rebound recovery', ACTIVE_WATERFALL: 'Active waterfall', SECULAR_BEAR: 'Secular bear' };
    const phase = String(reg.phase || '').toUpperCase();
    const gateTxt = reg.swing_gate_open
      ? `${PHASE_LABEL[phase] || phase}: swing gate OPEN — long swings permitted.`
      : (phase === 'ACTIVE_WATERFALL'
        ? 'ACTIVE_WATERFALL pauses tight-stop market chasing only; resting ARMED limits, RSI2, PEAD, defined-risk options and QUALITY_BOTTOM_FISH remain permitted.'
        : 'SECULAR_BEAR (falling 200 SMA) gates long tight-stop swings — bear-defense posture.');
    const regimeTitle = `4-phase SPY tape model (10y replay)${reg.as_of ? ` as of ${reg.as_of}` : ''}: SPY ${reg.spy != null ? '$' + num(reg.spy) : 'n/a'} ${reg.above_200sma ? 'above' : 'below'} 200SMA ${reg.sma200 != null ? '$' + num(reg.sma200) : ''}. ${gateTxt}`;
    const regimeChip = phase
      ? `<span class="rd-pill ${reg.swing_gate_open ? 'ok' : 'bad'}" title="${atq(regimeTitle)}">SPY ${esc(PHASE_LABEL[phase] || phase)} · swing gate ${reg.swing_gate_open ? 'OPEN' : 'PAUSED'}${kbadge('computed')}</span>`
      : (reg.spy != null ? `<span class="rd-pill ${reg.above_200sma ? 'ok' : 'bad'}">SPY ${reg.above_200sma ? 'above' : 'below'} 200SMA${kbadge('computed')}</span>` : '');
    const chips = [
      regimeChip,
      reg.r21 != null ? `<span class="rd-pill ${(reg.r21 || 0) >= 0 ? 'ok' : 'bad'}">SPY 21d ${pct(reg.r21)}</span>` : '',
      q.vix != null ? `<span class="rd-pill ${q.vix > 25 ? 'hot' : 'ok'}">VIX ${q.vix}${q.vix_21d_avg ? ` (avg ${q.vix_21d_avg})` : ''}</span>` : '',
    ].filter(Boolean).join('');
    const ctx = (rep.market_context || []).map(t => `<li>${fmtTokens(t)}</li>`).join('');
    if (!rows && !chips && !ctx) return '';
    return card(`Market context${q.sector ? ` — ${esc(q.sector)}` : ''}`, `
      ${chips ? `<div class="rd-pills" style="margin:0 0 10px;">${chips}</div>` : ''}${rows}
      ${ctx ? `<ul class="rd-list rd-list-cyan" style="margin-top:10px;">${ctx}</ul>` : ''}`);
  }

  // ---------- 8b. events & transmission (context only) --------------------------
  function transmissionCard(rep) {
    const chains = rep.transmission || [];
    const tape = rep.market_tape || {};
    const rows = (tape.rows || []).filter(r => r.d1 != null);
    if (!chains.length && !rows.length) return '';
    const BADGE = { CONFIRMED: 'ok', CONTRADICTED: 'bad', UNTESTED: '' };
    const chainHtml = chains.map(ch => {
      const dirUp = String(ch.direction || '').toUpperCase();
      const dirCls = dirUp.includes('TAIL') || dirUp === 'UP' || dirUp === 'BULLISH' ? 'rd-cmp-bull'
        : (dirUp.includes('HEAD') || dirUp === 'DOWN' || dirUp === 'BEARISH' ? 'rd-cmp-bear' : 'rd-cmp-cyan');
      const dirPill = dirUp ? `<span class="rd-pill ${dirCls === 'rd-cmp-bull' ? 'ok' : (dirCls === 'rd-cmp-bear' ? 'bad' : '')}">${esc(dirUp.toLowerCase())}</span>` : '';
      const steps = (ch.chain || []).map(s => {
        const kd = String(s.kind || '').toLowerCase();
        const kCol = kd === 'fact' ? 'ok' : (kd === 'inference' ? 'hot' : '');
        return `<li><span class="rd-pill ${kCol}" style="font-size:9px;padding:1px 6px;margin-right:4px;">${esc(kd)}</span>${fmtTokens(s.step)}</li>`;
      }).join('');
      const conf = (ch.confirm || []).map(c => {
        const mv = String(c.move || '').toLowerCase();
        const act = c.actual != null ? +c.actual : null;
        const actCls = act == null ? '' : (act >= 0 ? 'rd-pos-num' : 'rd-neg-num');
        const expCol = mv.includes('up') ? 'var(--green)' : (mv.includes('down') ? 'var(--rose-light)' : 'var(--text-muted)');
        return `<tr><td><b>${esc(c.symbol)}</b></td><td style="color:${expCol};font-weight:700;">${mv.includes('up') ? '▲ ' : (mv.includes('down') ? '▼ ' : '')}${esc(mv)}</td>
           <td class="num ${actCls}">${act != null ? pct(act) : '—'}</td></tr>`;
      }).join('');
      return `<div class="rd-cmp-box ${dirCls}">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;">
          <div style="font-size:11.5px;font-weight:800;color:var(--text-main);">${fmtTokens(ch.event)}</div>
          <div style="display:flex;gap:5px;align-items:center;">${dirPill}
            <span class="rd-pill ${BADGE[ch.tape_status] || ''}">${esc(ch.tape_status || 'UNTESTED')}</span></div>
        </div>
        <div class="rd-scen-meta">${esc(String(ch.status || '').toLowerCase())} · ${esc(String(ch.channel || '').toLowerCase().replace(/_/g, ' '))}
          · horizon ${esc(String(ch.horizon || '').replace(/_/g, ' '))}</div>
        ${steps ? `<ul class="rd-list" style="margin-top:4px;">${steps}</ul>` : ''}
        <div class="rd-note" style="margin-top:4px;"><b>Exposure:</b> ${fmtTokens(ch.exposure || '')}</div>
        ${conf ? `<table class="rd-table" style="margin-top:4px;"><tr><th>confirm</th><th>expected</th><th>actual (1d)</th></tr>${conf}</table>` : ''}
        ${ch.invalidate ? `<div class="rd-callout rd-callout-bear" style="margin-top:4px;"><b style="color:var(--rose-light)">Invalidates if:</b> ${fmtTokens(ch.invalidate)}</div>` : ''}
      </div>`;
    }).join('');
    const ext = tape.extended;
    const tapeGrid = rows.length ? `<div class="rd-stats" style="margin-top:10px;">${rows.map(r => {
      const isVix = String(r.symbol || '').toUpperCase().includes('VIX');
      const d1Good = isVix ? (+r.d1 <= 0) : (+r.d1 >= 0);
      const d1Col = d1Good ? 'var(--green)' : 'var(--rose-light)';
      const d5Col = r.d5 == null ? 'var(--text-muted)' : ((isVix ? (+r.d5 <= 0) : (+r.d5 >= 0)) ? 'var(--green)' : 'var(--rose-light)');
      return `<div class="rd-stat" style="border-top:2px solid ${d1Col};"><div class="k">${esc(r.symbol)}</div>
        <div class="v" style="color:${d1Col};">${pct(r.d1)}</div>
        <div class="s" style="color:${d5Col};">5d ${pct(r.d5)}</div></div>`;
    }).join('')}
      ${ext ? `<div class="rd-stat"><div class="k">${esc(ext.symbol)} ext</div><div class="v">${money(ext.price)}</div>
        <div class="s" style="color:${(ext.pct || 0) >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${ext.pct != null ? pct(ext.pct) + ' ext hours' : 'ext hours'}</div></div>` : ''}</div>
      <div class="rd-scen-meta" style="margin-top:4px;">tape as of ${esc(tape.as_of || 'unknown')}${tape.partial ? ' (partial — bar still forming)' : ''} · ${kbadge('computed')}</div>` : '';
    const dropped = (rep.audit && rep.audit.transmission_withheld) || [];
    const droppedHtml = dropped.length ? `<details style="margin-top:8px;"><summary class="rd-scen-meta">${dropped.length} chain(s) removed by code checks</summary>
      <ul class="rd-list">${dropped.map(w => `<li>${fmtTokens(w)}</li>`).join('')}</ul></details>` : '';
    return card('Events & transmission — context only ' + kbadge('scenario'), `
      <div class="rd-note" style="margin-bottom:8px;">Causal chains the writer considered — they inform the read and cannot change the verdict or the levels.</div>
      <div style="display:flex;flex-direction:column;gap:10px;">${chainHtml}</div>${tapeGrid}${droppedHtml}`, true);
  }

  // ---------- 8c. held position ------------------------------------------------
  function positionCard(rep) {
    const p = rep.position;
    if (!p || typeof p !== 'object') return '';
    const rows = [];
    const qty = +p.quantity || 0;
    const basis = +p.average_price || 0;
    const px = effectiveLive(rep) || +p.last_price || +p.current_price || (rep.as_of || {}).close;
    const accts = (p.accounts || []).filter(a => +a.quantity > 0);
    if (qty) rows.push(`<div class="rd-stat"><div class="k">Shares</div><div class="v">${qty} ${esc(p.side || 'LONG')}${kbadge('verified')}</div>
      <div class="s">${accts.length > 1 ? accts.map(a => `${esc(a.account)}: ${a.quantity} @ ${money(a.average_price)}`).join(' · ') : esc(p.account || '')}</div></div>`);
    if (basis) rows.push(`<div class="rd-stat"><div class="k">Cost basis</div><div class="v">${money(basis)}</div>
      <div class="s">${px ? 'live ' + money(px) : ''}</div></div>`);
    if (basis && px && qty) {
      const dir = String(p.side || 'LONG').toUpperCase() === 'SHORT' ? -1 : 1;
      const upl = (px - basis) * Math.abs(qty) * dir;
      const uplPct = 100 * ((px - basis) / basis) * dir;
      rows.push(`<div class="rd-stat"><div class="k">Unrealized P/L</div><div class="v" style="color:${upl >= 0 ? 'var(--green)' : 'var(--rose-light)'}">${upl >= 0 ? '+' : ''}$${upl.toFixed(0).replace(/\B(?=(\d{3})+(?!\d))/g, ',')}</div>
        <div class="s">${pct(uplPct)} on basis</div></div>`);
    }
    if (p.day_pnl != null && String(p.source || '').toUpperCase() !== 'PORTFOLIO')
      rows.push(`<div class="rd-stat"><div class="k">Day P/L</div><div class="v">${(+p.day_pnl >= 0 ? '+' : '')}$${(+p.day_pnl).toFixed(0).replace(/\B(?=(\d{3})+(?!\d))/g, ',')}</div>
      <div class="s">day move only</div></div>`);
    const legs = (p.options || []).filter(o => +o.quantity);
    const legsHtml = legs.length ? `<div class="rd-note" style="margin-top:8px;"><b>Option legs:</b> ${legs.map(o => `${o.quantity > 0 ? '+' : ''}${o.quantity} ${esc(String(o.symbol || '').trim())}`).join('; ')}</div>` : '';
    return `<div id="rd-pos-wrap">${card('Your position ' + kbadge('verified'), `<div class="rd-stats">${rows.join('')}</div>${legsHtml}`)}</div>`;
  }

  // ---------- 9. trade plans ---------------------------------------------------
  function levelsTable(rep) {
    const lv = rep.levels || {};
    const livePx = effectiveLive(rep) || +((rep.as_of || {}).close) || 0;
    const TONE = { entry_low: '#22d3ee', entry_high: '#22d3ee', trigger: '#fbbf24', stop: '#fb7185', target_1: '#34d399', target_2: '#10b981' };
    const order = ['entry_low', 'entry_high', 'trigger', 'stop', 'target_1', 'target_2'];
    const rows = order.filter(k => lv[k]).map(k => {
      const lp = +lv[k].price;
      const dist = (livePx > 0 && lp > 0) ? ((lp - livePx) / livePx) * 100 : null;
      const anchor = String(lv[k].name || lv[k].source || '').replace(/_/g, ' ');
      return `
      <tr><td style="color:${TONE[k] || 'inherit'};font-weight:700;white-space:nowrap;">${k.replace(/_/g, ' ')}</td>
          <td class="num"><b>${money(lp)}</b></td>
          <td class="num" style="color:${dist == null ? 'var(--text-muted)' : (dist >= 0 ? '#34d399' : '#fb7185')};font-size:11px;">${dist != null ? pct(dist) : '—'}</td>
          <td style="font-size:11px;color:var(--text-muted);">${esc(anchor)}</td></tr>`;
    }).join('');
    return rows ? `<table class="rd-table"><tr><th>level</th><th>price ${kbadge('computed')}</th><th>vs live</th><th>anchor</th></tr>${rows}</table>` : '';
  }

  function planCard(rep) {
    const p = rep.plan || {};
    const rejected = rep.audit && rep.audit.checks_passed === false;
    const parts = [];
    if (rejected) parts.push('<div class="rd-rejected">LEVELS REJECTED — context only, not an order.</div>');
    const lt = levelsTable(rep);
    if (lt) parts.push(`<div id="rd-levels-wrap">${lt}</div>`);
    if (p.recommended_shares) parts.push(`<div class="rd-note" style="margin-top:8px;"><b>Shares:</b> ${esc(p.recommended_shares)} at the risk budget${p.entry_max ? ` · entry max ${money(p.entry_max)}` : ''}</div>`);
    const menu = rep.options_menu || {};
    [['Tactical spread (30-50 DTE)', 'tactical_spread'], ['LEAPS (6-12 months)', 'leaps'], ['Income / CSP (20-50 DTE)', 'income_or_csp'],
     ['Covered call (14-60 DTE)', 'covered_call'], ['Weekly covered call (5-13 DTE)', 'weekly_covered_call']]
      .map(([t, k]) => ({ t, m: menu[k] || {} }))
      .filter(x => x.m && x.m.structure && x.m.structure !== 'NONE')
      .forEach(x => parts.push(`<div class="rd-tier"><div class="rd-tier-t">${x.t}</div>
        <div class="rd-note"><b>${esc(x.m.structure)}</b> — ${esc(x.m.summary || '')}</div></div>`));
    if ((menu.existing_legs || []).length) parts.push(`<div class="rd-note" style="margin-top:8px;"><b>Your option legs (untouched):</b> ${esc(menu.existing_legs.join('; '))}</div>`);
    (rep.scenarios || []).forEach(s => parts.push(
      `<div class="rd-tier"><div class="rd-tier-t">${esc(s.kind)} scenario — window to ${esc(s.window_end || '')}</div>
       <div class="rd-note">trigger ${money(s.trigger)} · stop ${money(s.stop)} · target ${money(s.target)}${s.thesis ? ` — ${fmtTokens(s.thesis)}` : ''}</div></div>`));
    if (!parts.length) return '';
    return card('Trade plan — levels, sizing & options', parts.join(''));
  }

  // ---------- evidence / risks / sources / audit --------------------------------
  function evidence(rep) {
    const specs = [
      ['✔ Model Concurrence — Where Passes Agree', rep.concurrence, 'rd-cmp-bull', 'rd-list-bull'],
      ['⚡ Conflicts & Tape Tensions', rep.conflicts, 'rd-cmp-amber', 'rd-list-amber'],
      ['📐 Technical Structure', rep.technicals, 'rd-cmp-cyan', 'rd-list-cyan'],
      ['📰 Catalyst & Tape News', rep.news, 'rd-cmp-violet', 'rd-list-violet'],
    ].filter(([, v]) => v && v.length);
    if (!specs.length) return '';
    const cols = specs.map(([t, v, boxCls, listCls]) =>
      `<div class="rd-cmp-box ${boxCls}">
        <div class="rd-cmp-head"><span>${t}</span><span class="rd-pill" style="font-size:9px;padding:1px 6px;">${v.length}</span></div>
        <ul class="rd-list ${listCls}">${v.map(x => `<li>${fmtTokens(x)}</li>`).join('')}</ul>
      </div>`).join('');
    return card('Evidence & Cross-Model Comparison', `<div class="rd-cols">${cols}</div>`, true);
  }

  function risks(rep) {
    const hasBull = Boolean(rep.why_now || rep.edge || rep.vs_alternatives);
    const hasBear = Boolean((rep.case_against && rep.case_against.length) || (rep.risks && rep.risks.length));
    if (!hasBull && !hasBear) return '';

    const bullParts = [];
    if (rep.why_now) bullParts.push(`<div class="rd-callout rd-callout-bull"><b style="color:var(--green)">Why now:</b> ${fmtTokens(rep.why_now)}</div>`);
    if (rep.edge) bullParts.push(`<div class="rd-callout rd-callout-cyan"><b style="color:var(--cyan)">The edge:</b> ${fmtTokens(rep.edge)}</div>`);
    if (rep.vs_alternatives) bullParts.push(`<div class="rd-callout"><b style="color:var(--text-main)">Vs. doing nothing or SPY:</b> ${fmtTokens(rep.vs_alternatives)}</div>`);

    const bearParts = [];
    if (rep.case_against && rep.case_against.length) {
      bearParts.push(`<div class="rd-subhead" style="color:var(--rose-light)">Adversarial Case Against</div>
        <ul class="rd-list rd-list-bear">${rep.case_against.map(t => `<li>${fmtTokens(t)}</li>`).join('')}</ul>`);
    }
    if (rep.risks && rep.risks.length) {
      bearParts.push(`<div class="rd-subhead" style="color:var(--amber)">Binary &amp; Structural Risks</div>
        <ul class="rd-list rd-list-amber">${rep.risks.map(t => `<li>${fmtTokens(t)}</li>`).join('')}</ul>`);
    }

    const cols = [];
    if (hasBull) {
      cols.push(`<div class="rd-cmp-box rd-cmp-bull">
        <div class="rd-cmp-head"><span>▲ Constructive Thesis, Edge &amp; Benchmark Comparison</span></div>
        ${bullParts.join('')}
      </div>`);
    }
    if (hasBear) {
      cols.push(`<div class="rd-cmp-box rd-cmp-bear">
        <div class="rd-cmp-head"><span>▼ Adversarial Case Against &amp; Key Risks</span></div>
        ${bearParts.join('')}
      </div>`);
    }
    return card('Thesis vs. Case Against — Side-by-Side Comparison', `<div class="${cols.length > 1 ? 'rd-cols' : ''}">${cols.join('')}</div>`, true);
  }

  function sources(rep) {
    const src = rep.sources || [];
    if (!src.length) return '';
    const rows = src.map(c =>
      `<div><span class="rd-tok rd-tok-src">S${c.n}</span> <a href="${atq(c.url)}" target="_blank" rel="noopener noreferrer">${esc(c.title)}</a>${c.topic ? ` <span class="topic">— ${esc(c.topic)}</span>` : ''} ${kbadge('verified')}</div>`).join('');
    return `<details class="rd-card rd-span rd-drawer" id="rd-sources-card"><summary>Sources (${src.length}) — grounded citations · as of ${esc(rep.date || '')}</summary>
      <div class="rd-sources">${rows}</div></details>`;
  }

  function audit(rep) {
    const a = rep.audit || {};
    const fails = (a.fails || []).map(f => `<div class="fail">✗ ${fmtTokens(f)}</div>`).join('');
    const all = a.withheld || [];
    const isRescue = (w) => w.startsWith('stop snapped ') || w.startsWith('ENTER downgraded to ARMED')
      || (w.startsWith('scenarios[') && w.includes(': normalized ('));
    const isDrop = (w) => !isRescue(w) && (w.startsWith('scenario dropped (') || w.startsWith('scenarios_bbb')
      || w.startsWith('vs_alternatives withheld') || /^(?:catalysts|scenarios)\[/.test(w) || w.includes('target_2 dropped')
      || w.includes('repeats figures') || /cites engine r:r/i.test(w));
    const rescues = all.filter(isRescue);
    const drops = all.filter(isDrop);
    const withheld = all.filter(w => !isRescue(w) && !isDrop(w));
    const unver = a.unverified_fields || [];
    const traces = (a.traces || []).length;
    const det = (label, rows, raw = false) => rows.length
      ? `<details><summary>${label}</summary>${rows.map(w => `<div>– ${raw ? hesc(w) : esc(w)}</div>`).join('')}</details>` : '';
    const advLow = String(a.adversary || 'n/a').toLowerCase();
    const revised = a.adversary_revised
      ? ` <span class="rd-pill ${advLow === 'pass' ? 'ok' : 'bad'}" title="${atq(a.adversary_first_fail || '')}">adversary fail → writer revised → ${esc(advLow)}</span>` : '';
    return `<div class="rd-audit rd-card rd-span">
      checks ${a.checks_passed ? '<b style="color:#34d399">PASSED</b>' : '<b class="fail">FAILED</b>'}
      · independent review ${esc(advLow)}${revised}
      · ${traces} traced numbers · ${withheld.length} withheld lines
      · ${rescues.length} contract rescues · ${drops.length} scenarios dropped
      ${fails}
      ${det(`${withheld.length} withheld lines (numbers in no source)`, withheld)}
      ${det(`${rescues.length} contract rescues (deliberate code repairs — not writer errors)`, rescues)}
      ${det(`${drops.length} scenarios dropped / stop-reference fixes`, drops)}
      ${det(`${unver.length} unverified fields (citing search/news summaries rather than primary SEC/broker feeds)`, unver, true)}
      ${((a.narrative_audit && (a.narrative_audit.summary || []).length + (a.narrative_audit.independent || []).length) > 0)
        ? det(`${(a.narrative_audit.summary || []).length + (a.narrative_audit.independent || []).length} narrative audit findings on Model A / Model B (arithmetics, options chains, vol regime — prose NOT corrected)`,
          [...(a.narrative_audit.summary || []).map(w => `Model A: ${w}`), ...(a.narrative_audit.independent || []).map(w => `Model B: ${w}`)], true)
        : ''}
    </div>`;
  }

  // ---------- render ------------------------------------------------------------
  async function fetchBars(ticker, dateStr) {
    const q = dateStr && /^\d{4}-\d{2}-\d{2}$/.test(dateStr) ? `?date=${dateStr}&limit=1000` : '?limit=1000';
    const r = await fetch(`/api/research/${encodeURIComponent(ticker)}/candles${q}`);
    if (!r.ok) return [];
    const d = await r.json();
    const seen = new Set();
    return (d.candles || [])
      .filter(b => b && b.time && Number.isFinite(+b.close) && Number.isFinite(+b.open) && Number.isFinite(+b.high) && Number.isFinite(+b.low))
      .map(b => ({ time: String(b.time).slice(0, 10), open: +b.open, high: +b.high, low: +b.low, close: +b.close }))
      .filter(b => !seen.has(b.time) && seen.add(b.time))
      .sort((a, b) => (a.time < b.time ? -1 : 1));
  }

  function setLiveQuote(q) {
    const px = +(q && (q.price ?? q.live_price ?? q.last_price));
    if (!activeState || !(px > 0) || !activeState.el) return;
    const qSym = String((q && (q.ticker || q.symbol)) || '').toUpperCase();
    if (qSym && qSym !== String(activeState.ticker || '').toUpperCase()) return;
    const prevPx = activeState.livePrice;
    activeState.livePrice = px;
    activeState.liveQuote = q;
    const { el, rep, bars, nBars, showCtx, hasRail } = activeState;
    const chip = el.querySelector('#rd-live-chip');
    if (chip) chip.innerHTML = liveChipInner(rep);
    const kpis = el.querySelector('#rd-hero-kpis');
    if (kpis) kpis.innerHTML = heroKpis(rep);
    const lvw = el.querySelector('#rd-levels-wrap');
    if (lvw) lvw.innerHTML = levelsTable(rep);
    const posw = el.querySelector('#rd-pos-wrap');
    if (posw) posw.outerHTML = positionCard(rep);
    const scenw = el.querySelector('#rd-scen-wrap');
    if (scenw) scenw.outerHTML = scenarioBar(rep, !hasRail);

    const chartEl = el.querySelector('#rd-chart');
    if (chartEl && chartEl._rd_ser) {
      if (chartEl._rd_live_line) {
        try {
          chartEl._rd_live_line.applyOptions({ price: px, title: `LIVE $${px.toFixed(2)}` });
        } catch (e) {}
      } else if (bars && bars.length) {
        drawChart(chartEl, rep, bars, nBars, showCtx);
      }
      if (prevPx && Math.abs(px - prevPx) / prevPx > 0.03 && bars && bars.length) {
        drawChart(chartEl, rep, bars, nBars, showCtx);
      }
    }
  }

  async function render(el, ticker, dateStr) {
    if (!el) return;
    const prevChart = el.querySelector && el.querySelector('#rd-chart');
    if (prevChart) {
      if (prevChart._rd_ro) { try { prevChart._rd_ro.disconnect(); } catch (e) {} prevChart._rd_ro = null; }
      if (prevChart._rd_theme_mo) { try { prevChart._rd_theme_mo.disconnect(); } catch (e) {} prevChart._rd_theme_mo = null; }
      if (prevChart._rd_chart) { try { prevChart._rd_chart.remove(); } catch (e) {} prevChart._rd_chart = null; }
    }
    const currentRenderId = `${ticker}_${dateStr || ''}_${Date.now()}`;
    el.dataset.rdRenderId = currentRenderId;
    el.innerHTML = `<div class="empty-state-box"><div class="empty-state-icon">🧭</div>
      <div class="empty-state-title">Loading decision report…</div></div>`;
    let rep = null;
    try {
      const q = dateStr && /^\d{4}-\d{2}-\d{2}$/.test(dateStr) ? `?date=${dateStr}` : '';
      const r = await fetch(`/api/research/${encodeURIComponent(ticker)}/report-json${q}`);
      if (r.ok) rep = await r.json();
    } catch (e) { /* fall through to empty state */ }
    if (el.dataset.rdRenderId !== currentRenderId) return;
    if (!rep || rep.kind !== 'computed') {
      activeState = null;
      el.innerHTML = `<div class="empty-state-box"><div class="empty-state-icon">🧭</div>
        <div class="empty-state-title">No Decision Report</div>
        <div class="empty-state-desc">No structured report exists for ${String(ticker).replace(/[^A-Za-z0-9.\-:]/g, '')}. Run deep research to produce one.</div></div>`;
      return;
    }

    const hdrTxt = (document.getElementById('hdr-live-price') || {}).innerText || '';
    const hdrPx = +hdrTxt.replace(/[^0-9.]/g, '') || 0;
    const statePx = +(window.State && window.State.reportData && window.State.reportData.live_price) || 0;
    const seedLive = statePx || hdrPx || +((rep.as_of || {}).live) || 0;
    const rejected = rep.audit && rep.audit.checks_passed === false;
    activeState = { el, ticker, rep, bars: [], nBars: 126, showCtx: !rejected, hasRail: false, livePrice: seedLive, liveQuote: null };

    const posHtml = positionCard(rep);
    const planHtml = planCard(rep);
    const hasRail = Boolean(posHtml || planHtml);
    activeState.hasRail = hasRail;

    el.innerHTML = `<div class="rd-wrap">
      ${hero(rep)}
      ${dualLensCard(rep)}
      ${exEarningsCard(rep)}
      ${thesisCard(rep)}
      <div class="${hasRail ? 'rd-workspace' : ''}">
        <div class="rd-ws-main">
          ${chartCard(rep, activeState.showCtx)}
          ${scenarioBar(rep, !hasRail)}
        </div>
        ${hasRail ? `<div class="rd-ws-rail">${posHtml}${planHtml}</div>` : ''}
      </div>
      ${horizons(rep)}
      ${catalystTimeline(rep)}
      ${risks(rep)}
      ${evidence(rep)}
      <div class="rd-grid">
        ${riskPanel(rep, activeState.bars)}
        ${marketContext(rep)}
        ${fundamentals(rep)}
        ${transmissionCard(rep)}
        ${sources(rep)}
        ${audit(rep)}
      </div>
    </div>`;

    const chartEl = el.querySelector('#rd-chart');
    drawChart(chartEl, rep, activeState.bars, activeState.nBars, activeState.showCtx);

    function updateBars(newBars) {
      if (!newBars || !newBars.length || !activeState || activeState.el !== el) return;
      activeState.bars = newBars;
      drawChart(chartEl, rep, activeState.bars, activeState.nBars, activeState.showCtx);
      const ddContainer = el.querySelector('#rd-dd');
      if (ddContainer) {
        ddContainer.innerHTML = drawdownSvg(activeState.bars);
      }
    }

    el.querySelectorAll('.rd-range').forEach(btn => btn.addEventListener('click', () => {
      el.querySelectorAll('.rd-range').forEach(x => x.classList.remove('on'));
      btn.classList.add('on');
      activeState.nBars = parseInt(btn.dataset.n, 10);
      drawChart(chartEl, rep, activeState.bars, activeState.nBars, activeState.showCtx);
    }));

    const ctxBtn = el.querySelector('#rd-ctx-toggle');
    if (ctxBtn) {
      ctxBtn.addEventListener('click', () => {
        activeState.showCtx = !activeState.showCtx;
        ctxBtn.classList.toggle('on', activeState.showCtx);
        drawChart(chartEl, rep, activeState.bars, activeState.nBars, activeState.showCtx);
      });
    }

    // Fetch real-time stock quote & historical candles in parallel
    fetch(`/api/quote/${encodeURIComponent(ticker)}`)
      .then(r => (r.ok ? r.json() : null))
      .then(q => {
        if (el.dataset.rdRenderId === currentRenderId && q && q.price) {
          q.ticker = q.ticker || ticker;
          if (window.syncHeaderLiveQuote) window.syncHeaderLiveQuote(q);
          setLiveQuote(q);
        }
      })
      .catch(() => {});

    fetchBars(ticker, dateStr).then(loadedBars => {
      if (el.dataset.rdRenderId !== currentRenderId) return;
      if (loadedBars && loadedBars.length) {
        updateBars(loadedBars);
      } else {
        const noDataNote = el.querySelector('#rd-chart .rd-note');
        if (noDataNote) noDataNote.innerHTML = 'No price history available.';
      }
    }).catch(() => {
      if (el.dataset.rdRenderId !== currentRenderId) return;
      const noDataNote = el.querySelector('#rd-chart .rd-note');
      if (noDataNote) noDataNote.innerHTML = 'Price history unavailable.';
    });
  }

  return { render, setLiveQuote };
})();
