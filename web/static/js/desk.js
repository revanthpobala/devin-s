if (typeof pbBadge !== 'function') {
  window.pbBadge = function(pb) {
    if (pb === 1 || pb === 1.0 || pb === true) {
      return ` <span class="pill green" title="PB funnel set (Signal Pack bit 32) — measured era-stable positive" style="font-size:9px; padding:1px 5px; margin-top:2px;">PB</span>`;
    }
    if (pb === 0 || pb === 0.0 || pb === false) {
      return ` <span class="pill" title="No PB funnel — measured era-unstable / negative" style="font-size:9px; padding:1px 5px; margin-top:2px; color:var(--text-muted);">no PB</span>`;
    }
    return '';
  };
}

window.AppDesk = {
  _activeRecordScope: 'gated',

  async triggerDeep(ticker, btn, tier = 'MID') {
    try {
      if (btn) {
        btn.disabled = true;
        btn.innerText = '⏳ Queued...';
      }
      await window.AppApi.triggerResearch(ticker, 'full', null, true, tier);
      setTimeout(() => { window.AppDesk.loadToday(); }, 1200);
    } catch (e) {
      alert('Failed to trigger research: ' + e);
      if (btn) {
        btn.disabled = false;
        btn.innerText = '🔬 Run deep';
      }
    }
  },

  // Memoised renderers for the slow-changing regime/action blocks. The Today desk rebuilds its
  // entire DOM every 6s, so these blocks are rendered once per distinct payload instead of
  // re-parsing a large subtree (movers, ledger, calibration tables) on every poll.
  _memo: {},

  memoRender(key, data, fn) {
    let sig;
    try { sig = JSON.stringify(data); } catch (e) { sig = String(Date.now()); }
    if (this._memo[key] && this._memo[key].sig === sig) return this._memo[key].html;
    const html = fn(data);
    this._memo[key] = { sig, html };
    return html;
  },

  renderDeployPlan(plan) {
    if (!plan || plan.error || !plan.tranches) return '';
    const money = (v) => `$${Math.round(v || 0).toLocaleString()}`;
    const pf = plan.portfolio || {};
    const cx = plan.context || {};
    const sz = plan.sizing || {};
    const orderRow = (o) => `<div style="display:flex; justify-content:space-between; gap:10px; font-family:var(--font-mono); font-size:11px; padding:3px 0; border-top:1px dashed var(--border);"><b>${o.ticker}</b><span>${o.type} ${o.shares} @ ${o.entry}</span><span style="color:var(--text-dim);">stop ${o.stop} · T1 ${o.target} · R:R ${o.rr}</span><span>${money(o.notional)} · risk ${money(o.risk)} · wt ${o.weight_after_pct}%</span></div>`;
    const tranche = (t) => `<div style="flex:1 1 220px; min-width:200px; background:var(--bg-main); border:1px solid var(--border); border-radius:6px; padding:8px 10px;"><div style="font-size:10px; font-weight:900; letter-spacing:0.6px; color:var(--text-dim);">${t.label.toUpperCase()}</div><div style="font-size:14px; font-weight:900; font-family:var(--font-mono);">${money(t.budget)}</div>${(t.orders || []).length ? t.orders.map(orderRow).join('') : '<div style="font-size:10.5px; color:var(--text-dim); margin-top:4px;">no qualifying order</div>'}</div>`;
    const vet = (plan.vetoes || []).map(v => `<span style="font-size:10px; font-family:var(--font-mono); color:var(--text-dim);"><b>${v.ticker}</b> ${v.veto}</span>`).join(' · ');
    const conc = (plan.concentration || []).map(c => `${c.ticker} ${c.weight_pct}%`).join(' · ');
    let rsHtml = '';
    const rc = plan.rs_core;
    if (rc && rc.available && Array.isArray(rc.leaders) && rc.leaders.length) {
      const escH = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
      const bb = rc.barbell || {}, rg = rc.regime || {}, bt = rc.backtest_10y || {}, acc = rc.accumulation_tranche || {};
      const totNlv = Number(pf.total || 0);
      const swaps = (rc.vetoed_swaps || []).map(s => `<span style="color:#f43f5e;"><b>${escH(s.ticker)}</b> (${escH(s.verdict)})</span>`).join(', ');
      let accumHtml = '';
      if (acc.active) {
        const accRows = (acc.orders || []).length ? acc.orders.map(o => {
          const tkS = encodeURIComponent(String(o.ticker || ''));
          return `<div onclick="window.open('/research/${tkS}','_blank')" style="cursor:pointer; display:flex; justify-content:space-between; gap:10px; flex-wrap:wrap; font-family:var(--font-mono); font-size:11px; padding:4px 0; border-top:1px dashed rgba(16,185,129,0.25);">
            <span><b style="color:#10b981;">${escH(o.ticker)}</b> <span style="color:var(--text-dim);">(${escH(o.sector)})</span></span>
            <span>buy <b>${Number(o.shares)} sh</b> @ $${Number(o.price).toFixed(2)} (<b>${money(o.notional)}</b>)</span>
            <span style="color:#f59e0b;">${Number(o.pullback_60d_pct).toFixed(1)}% off 60d hi · 12m +${Number(o.ret_12_1m_pct).toFixed(0)}% · 200SMA $${Number(o.sma200).toFixed(2)}</span>
            <span style="color:${o.dr_verdict ? '#10b981' : 'var(--text-dim)'};">${o.dr_verdict ? '✅ ' + escH(o.dr_verdict) : '⏳ Unvetted'} · no -4% stop</span>
          </div>`;
        }).join('') : `<div style="font-size:11px; color:var(--text-dim); margin-top:4px;">${(rc.drawdown_sale_leaders || []).slice(0, 6).map(x => `<b>${escH(x.ticker)}</b> (${x.pullback_60d_pct}% off hi, 12m +${x.ret_12_1m_pct}%)`).join(' · ') || 'No qualifying pullback leaders'}</div>`;
        accumHtml = `<div style="margin-top:8px; padding:8px 12px; border-radius:6px; background:rgba(16,185,129,0.07); border:1px solid rgba(16,185,129,0.35);">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; font-size:11.5px;">
            <span><b>🎁 LONG-TERM DRAWDOWN ACCUMULATION · TRANCHE ${Number(acc.tranche_level)}/3 UNLOCKED</b> <span style="font-family:var(--font-mono); font-size:10.5px; color:var(--text-dim);">(SPY ${rg.spy_dd_52w_pct}% off 52w high · 10Y <b>+${bt.dd_accum_cagr || 23.2}%/yr</b>, 12M fwd WR 75-100%)</span></span>
            <b style="font-family:var(--font-mono); color:#10b981;">From Reserve: ${money(acc.committed || acc.budget)} (${money(acc.reserve_after_accum)} cash left)</b>
          </div>
          ${accRows}
        </div>`;
      }
      const lRows = rc.leaders.map(x => {
        const drCol = x.dr_verdict ? '#10b981' : 'var(--text-dim)';
        const drTxt = x.dr_verdict ? `✅ ${escH(x.dr_verdict)}` : '⏳ Unvetted';
        const usdTxt = totNlv > 0 ? `$${Math.round(totNlv * (x.portfolio_weight_pct / 100)).toLocaleString()}` : '–';
        const tkSafe = encodeURIComponent(String(x.ticker || ''));
        const dtSafe = String(x.dr_date || '').replace(/[^0-9-]/g, '');
        return `<tr onclick="if(event.metaKey||event.ctrlKey){window.open('/research/${tkSafe}','_blank');return;} if(window.AppSwing&&'${dtSafe}'){AppSwing.openReportModal('${dtSafe}',decodeURIComponent('${tkSafe}'),'plan',event);}else{window.open('/research/${tkSafe}','_blank');}" style="cursor:pointer; border-top:1px solid var(--border);">
          <td style="padding:4px 6px; color:var(--text-dim);">${Number(x.rank)}</td>
          <td style="padding:4px 6px; font-weight:800; color:var(--cyan);">${escH(x.ticker)}</td>
          <td style="padding:4px 6px; color:var(--text-dim);">${escH(x.sector)}</td>
          <td style="padding:4px 6px; text-align:right;">$${Number(x.price).toFixed(2)}</td>
          <td style="padding:4px 6px; text-align:right; color:#10b981;">+${Number(x.ret_12_1m_pct).toFixed(1)}% / +${Number(x.ret_6m_pct).toFixed(1)}%</td>
          <td style="padding:4px 6px; text-align:right; font-weight:800;">${Number(x.portfolio_weight_pct).toFixed(2)}% <span style="color:var(--text-dim); font-weight:400;">(${usdTxt})</span></td>
          <td style="padding:4px 6px; text-align:right; color:var(--text-dim);">$${Number(x.sma50).toFixed(2)}</td>
          <td style="padding:4px 6px; color:${drCol};">${drTxt}</td>
        </tr>`;
      }).join('');
      const sc = rc.stealth_clusters || [];
      const stealthHtml = sc.length ? `<div style="margin-top:8px; padding:7px 11px; border-radius:6px; background:rgba(168,85,247,0.07); border:1px solid rgba(168,85,247,0.35);">
        <div style="font-size:11px; font-weight:900; color:#a855f7; letter-spacing:0.3px;">🔥 STEALTH SUB-INDUSTRY CLUSTERS <span style="font-weight:400; color:var(--text-dim); font-size:10px;">(≥3 Stage-2 leaders firing in one narrow GICS bucket)</span></div>
        <div style="display:flex; flex-wrap:wrap; gap:6px; margin-top:5px;">
          ${sc.map(c => `<button onclick="if(window.AppChat&&AppChat.send)AppChat.send('Why are ${escH(c.tickers.join(', '))} all leading in ${escH(c.sub_industry)} right now? What shared fundamental driver and is it already extended?');" title="Ask Chat why this narrow bucket is leading" style="cursor:pointer; text-align:left; padding:4px 9px; border-radius:6px; background:var(--bg-surface); border:1px solid rgba(168,85,247,0.4); font-size:10.5px;">
            <b style="color:#a855f7;">${escH(c.sub_industry)}</b> <span style="font-family:var(--font-mono); color:var(--text-dim);">(${Number(c.count)})</span>
            <span style="font-family:var(--font-mono); color:#10b981;"> +${Number(c.avg_ret_12_1m_pct).toFixed(0)}% 12m</span>
            <div style="font-family:var(--font-mono); font-size:10px; color:var(--text-main);">${escH(c.tickers.join(' · '))}</div>
          </button>`).join('')}
        </div>
      </div>` : '';
      rsHtml = `${accumHtml}${stealthHtml}<details style="margin-top:10px; padding-top:8px; border-top:1px solid var(--border);">
        <summary style="cursor:pointer; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; font-size:11.5px;">
          <span><b>🏆 70/30 BARBELL · RS-CORE COMPOUNDERS</b> <span style="font-family:var(--font-mono); font-size:10.5px; color:var(--text-dim);">· Core <b>${bb.core_vol_scaled_pct}%</b> NLV (RV20 ${rg.spy_rv20_pct}% → ${Math.round((rg.vol_scale || 1) * 100)}% throttle)${bb.dd_accum_active_pct ? ` · Drawdown Accum <b>${bb.dd_accum_active_pct}%</b>` : ` · Tactical <b>${bb.tactical_active_pct}%</b>`} · Cash <b>${bb.cash_reserve_pct}%</b> · 10Y <b>+${bt.barbell_70_30_cagr}%/yr</b> (DD ${bt.barbell_70_30_dd}%, Sh ${bt.barbell_70_30_sharpe}, Calmar ${bt.barbell_70_30_calmar})</span></span>
          <button class="btn secondary" onclick="event.stopPropagation(); AppDesk.queueRsCoreResearch(this)" style="padding:2px 8px; font-size:10px; font-weight:800;">🔬 Queue Unvetted for Deep Research</button>
        </summary>
        ${swaps ? `<div style="margin-top:5px; font-size:10.5px; font-family:var(--font-mono);">🛡️ Auto-vetoed &amp; replaced by Deep Research: ${swaps}</div>` : ''}
        <div style="overflow-x:auto; margin-top:6px;">
          <table style="width:100%; border-collapse:collapse; font-size:11px; font-family:var(--font-mono);">
            <thead><tr style="color:var(--text-dim); text-align:left;"><th style="padding:3px 6px;">#</th><th style="padding:3px 6px;">Ticker</th><th style="padding:3px 6px;">GICS Sector (≤4)</th><th style="padding:3px 6px; text-align:right;">Price</th><th style="padding:3px 6px; text-align:right;">RS (12-1m / 6m)</th><th style="padding:3px 6px; text-align:right;">Target Wt (NLV)</th><th style="padding:3px 6px; text-align:right;">50-SMA Trail</th><th style="padding:3px 6px;">Deep Research</th></tr></thead>
            <tbody>${lRows}</tbody>
          </table>
        </div>
      </details>`;
    }
    return `
    <div class="station-card" style="padding:12px 18px; border-left:4px solid var(--cyan-glow);">
      <div style="display:flex; align-items:center; gap:9px; margin-bottom:6px; flex-wrap:wrap;">
        <span style="font-size:13px; font-weight:900; letter-spacing:0.7px;">DEPLOY PLAN</span>
        <span style="font-size:10px; font-family:var(--font-mono); color:var(--text-dim);">dry powder ${money((pf.dry_powder || {}).total)} (${pf.dry_powder_pct}% of ${money(pf.total)}) · risk ${sz.risk_pct_per_name}% per name · name cap ${sz.name_cap_pct}% · min R:R ${sz.min_rr}</span>
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">${plan.tranches.map(tranche).join('')}</div>
      ${vet ? `<div style="margin-top:7px; line-height:1.6;">Skipped: ${vet}</div>` : ''}
      ${cx.vix_band ? `<div style="margin-top:6px; font-size:11px;"><b>VIX ${cx.vix} · ${cx.vix_band.range} · ${cx.vix_band.sentiment}</b>: ${cx.vix_band.pace}. Options: ${cx.vix_band.options}.${(plan.income_candidates || []).length ? ` Over the ${sz.held_cap_pct}% cap, covered-call candidates: <b>${plan.income_candidates.join(', ')}</b>.` : ''}</div>` : ''}
      ${conc ? `<div style="margin-top:5px; font-size:10px; font-family:var(--font-mono); color:var(--text-dim);">Concentration: ${conc}</div>` : ''}
      <div style="margin-top:5px; font-size:10px; color:var(--text-dim);">VIX ${cx.vix ?? '–'} · Fear &amp; Greed ${cx.fear_greed ?? '–'} · ${cx.tide || ''}. ${plan.note || ''}</div>
      ${rsHtml}
    </div>`;
  },

  async queueRsCoreResearch(btn) {
    if (btn) { btn.disabled = true; btn.textContent = '⏳ Queueing…'; }
    try {
      const r = await fetch('/api/trades/rs-core/queue-research', { method: 'POST' });
      const j = await r.json();
      if (btn) btn.textContent = j && j.count ? `✅ Queued ${j.count} (${(j.queued || []).join(', ')})` : '✅ All Vetted / Queued';
    } catch (e) {
      if (btn) { btn.disabled = false; btn.textContent = '⚠️ Retry Queue'; }
    }
  },

  renderAlertSetups(d) {
    if (!d) return '';
    const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const setups = d.setups || {};
    const names = Object.keys(setups);
    if (!names.length) {
      if (!d.computing && !d.error) return '';
      return `
      <div class="station-card" style="padding:10px 18px; border-left:4px solid var(--amber);">
        <div style="font-size:12px; font-weight:900; letter-spacing:0.7px; margin-bottom:4px;">EMAIL ALERT SETUPS — 21-BAR R vs TAPE</div>
        <div style="font-size:11px; color:${d.error ? 'var(--rose-light)' : 'var(--text-muted)'};">${d.error ? `⚠️ Refresh error: ${esc(d.error)}` : '⏳ Computing 21-bar replay across Daily LONG email alerts…'}</div>
      </div>`;
    }
    const f = (v, dp = 2) => (v === null || v === undefined ? '–' : Number(v).toFixed(dp));
    const row = (k) => {
      const e = setups[k] || {};
      const st = e.status || 'NOT ENOUGH DATA';
      const isPos = st === 'POSITIVE';
      const stCol = isPos ? 'var(--green)' : (st === 'NO EDGE' ? 'var(--rose-light)' : 'var(--amber)');
      const valCol = isPos ? 'var(--green)' : 'var(--text-muted)';
      const retOnly = e.graded_by === 'ret_21d_vs_spy_pct';
      const extras = [
        e.pending ? `+${e.pending} pending` : '',
        e.skipped ? `${e.skipped} skipped` : '',
        e.stop_too_close ? `${e.stop_too_close} stop<0.5%` : '',
      ].filter(Boolean).join(', ');
      const rPart = retOnly ? '' : `<span>R ${f(e.mean_r)} / med ${f(e.median_r)}</span><span style="color:${valCol};">vs tape ${f(e.mean_r_rel)} (ex5 ${f(e.mean_r_rel_ex_top5)})</span><span>win ${f(e.win_pct, 0)}%</span>`;
      const spyPart = `<span style="color:${valCol};">vs SPY 5/10/21d ${f(e.ret_5d_vs_spy_pct)}% (ex5 ${f(e.ret_5d_vs_spy_ex_top5_pct)}%) / ${f(e.ret_10d_vs_spy_pct)}% (ex5 ${f(e.ret_10d_vs_spy_ex_top5_pct)}%) / ${f(e.ret_21d_vs_spy_pct)}% (ex5 ${f(e.ret_21d_vs_spy_ex_top5_pct)}%)</span>`;
      const ciUnit = retOnly ? '%' : 'R';
      const ciDays = e.days != null ? ` (${e.days}d)` : '';
      const ciPart = e.ci95_low != null ? `<span>CI [${f(e.ci95_low)}${ciUnit}, ${f(e.ci95_high)}${ciUnit}]${ciDays}</span>` : '';
      return `<div style="display:flex; gap:12px; flex-wrap:wrap; font-family:var(--font-mono); font-size:11px; padding:3px 0; border-top:1px dashed var(--border);"><b style="min-width:190px;">${esc(k)}</b><span>n ${e.n || 0}${extras ? ` (${extras})` : ''}</span>${rPart}${spyPart}${ciPart}<span>breadth ${f(e.breadth_pct, 0)}% of ${e.tickers || 0}</span><span style="color:${stCol};">${esc(st)}</span></div>`;
    };
    return `
    <details class="station-card" style="padding:10px 18px; border-left:4px solid var(--amber);">
      <summary style="cursor:pointer; font-size:12px; font-weight:900; letter-spacing:0.7px;">EMAIL ALERT SETUPS — v${esc(d.scorer_version || '?')} vs SPY &amp; TAPE${d.as_of ? ` <span style="font-weight:600; font-size:10px; color:var(--text-muted);">· as of ${esc(d.as_of)}</span>` : ''}</summary>
      <div style="margin-top:6px;">
        ${names.map(row).join('')}
        ${d.error ? `<div style="margin-top:4px; font-size:10px; color:var(--amber);">⚠️ Last refresh warning: ${esc(d.error)}</div>` : ''}
        <div style="margin-top:5px; font-size:10px; color:var(--text-dim);">${esc(d.note || '')}</div>
      </div>
    </details>`;
  },

  _refreshAlertSetups() {
    const el = document.getElementById('desk-alert-setups');
    if (!el || (Date.now() - (this._alertSetupsAt || 0)) < 300000) return;
    this._alertSetupsAt = Date.now();
    fetch('/api/notifications/trust').then(r => r.json()).then(t => this._fillSide('desk-alert-setups', this.renderAlertSetups(t && t.alert_setups))).catch(() => {});
  },

  // The side panels fetch on their own timers and a full render rebuilds their divs empty, so the last
  // good HTML is kept and put back instead of leaving a blank until the next timer fires.
  _fillSide(id, html) {
    this._side = this._side || {};
    this._side[id] = html;
    const el = document.getElementById(id);
    if (el) el.innerHTML = html;
  },

  _restoreSide() {
    const side = this._side || {};
    for (const id of ['desk-premarket', 'desk-macro', 'desk-deploy-plan', 'desk-alert-setups', 'desk-thesis', 'desk-regime-lane']) {
      const el = document.getElementById(id);
      if (el && side[id] !== undefined) el.innerHTML = side[id];
    }
    this._refreshPremarket();
    this._refreshMacro();
    this._refreshDeployPlan();
    this._refreshAlertSetups();
    this._refreshThesis();
    this._refreshRegimeLane();
    if (document.getElementById('desk-bench-chart') && window.AppWatchlist && typeof window.AppWatchlist.loadBenchmarkChart === 'function') {
      window.AppWatchlist.loadBenchmarkChart('desk-bench-chart');
    }
  },

  renderPremarket(d) {
    const idx = (d && d.indexes) || [];
    const gaps = (d && d.gap_watch) || [];
    const earns = (d && d.earnings_soon) || [];
    if (!idx.length && !gaps.length && !earns.length) return '';
    const px = (v) => (v !== null && v !== undefined && Number(v) > 0) ? `$${Number(v).toFixed(2)}` : '–';
    const pct = (v) => {
      if (v === null || v === undefined || Number.isNaN(Number(v))) return '–';
      const n = Number(v);
      const col = n > 0 ? 'var(--green)' : (n < 0 ? 'var(--rose-light)' : 'var(--text-dim)');
      return `<span style="color:${col}; font-weight:700;">${n > 0 ? '+' : ''}${n.toFixed(2)}%</span>`;
    };
    const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const idxRows = idx.map(r => {
      const regCol = r.regime === 'LONG_GAMMA' ? 'var(--green)' : (r.regime === 'SHORT_GAMMA' ? 'var(--rose-light)' : 'var(--text-dim)');
      const emTxt = r.em_dollar ? `±$${Number(r.em_dollar).toFixed(2)} (${px(r.em_low)}–${px(r.em_high)})` : '–';
      const maTxt = `${px(r.ema20)} / ${px(r.sma50)} / ${px(r.sma200)}`;
      return `<tr style="border-top:1px dashed var(--border); font-family:var(--font-mono); font-size:11px;">
        <td style="padding:4px 8px 4px 0; font-weight:800;">${esc(r.symbol)}</td>
        <td style="padding:4px 8px;">${px(r.spot)} ${pct(r.gap_pct)}</td>
        <td style="padding:4px 8px; color:var(--text-dim);">${px(r.pdl)} – ${px(r.pdh)}</td>
        <td style="padding:4px 8px;">${emTxt}</td>
        <td style="padding:4px 8px;">${px(r.gamma_flip)}</td>
        <td style="padding:4px 8px;">${px(r.put_wall)} / ${px(r.call_wall)}</td>
        <td style="padding:4px 8px; color:var(--text-dim);">${maTxt}</td>
        <td style="padding:4px 0 4px 8px; color:${regCol}; font-weight:700;">${esc(r.regime || '–')}</td>
      </tr>`;
    }).join('');
    const flagStyle = (f) => f === 'GAP_THROUGH_STOP' ? 'color:var(--rose-light); font-weight:800;'
      : f === 'GAPPING_INTO_ZONE' ? 'color:var(--green); font-weight:800;'
      : f === 'GAP_THROUGH_T1' ? 'color:var(--cyan-glow); font-weight:800;'
      : f === 'GAP_PAST_ZONE' ? 'color:var(--amber, #f59e0b); font-weight:800;'
      : 'color:var(--amber, #f59e0b); font-weight:700;';
    const fmtZone = (z) => {
      if (!z || z[0] === null || z[0] === undefined) return '';
      return (z[1] !== undefined && Number(z[1]) !== Number(z[0])) ? `${px(z[0])}–${px(z[1])}` : px(z[0]);
    };
    const gapHtml = gaps.length ? `<div style="margin-top:8px; padding-top:6px; border-top:1px dashed var(--border);">
      <div style="font-size:10.5px; font-weight:800; color:var(--text-dim); margin-bottom:4px;">PRE-OPEN GAP &amp; TRIGGER RADAR</div>
      <div style="display:flex; flex-wrap:wrap; gap:6px;">${gaps.map(g => {
        const ref = g.flag === 'GAP_THROUGH_STOP' ? `stop ${px(g.stop)}`
          : g.flag === 'GAP_THROUGH_T1' ? `T1 ${px(g.target_1)}`
          : g.zone ? `zone ${fmtZone(g.zone)}` : '';
        const zdist = (g.gap_to_zone_pct !== null && g.gap_to_zone_pct !== undefined && g.gap_to_zone_pct !== 0)
          ? ` (${g.gap_to_zone_pct > 0 ? '+' : ''}${Number(g.gap_to_zone_pct).toFixed(1)}% vs zone)` : '';
        const heldTag = g.held ? `<span style="background:rgba(59,130,246,0.18); color:#60a5fa; border-radius:3px; padding:0 4px; font-size:9px; font-weight:800; margin-right:3px;">HELD</span>` : '';
        return `<span onclick="window.open('/research/${encodeURIComponent(g.ticker)}','_blank')" style="cursor:pointer; font-family:var(--font-mono); font-size:10.5px; padding:3px 8px; border:1px solid var(--border); border-radius:5px; background:var(--bg-main);">${heldTag}<b>${esc(g.ticker)}</b> <span style="${flagStyle(g.flag)}">${esc(g.flag.replace(/_/g,' '))}</span> ${px(g.price)} (${pct(g.gap_pct)})${ref ? ` · ${ref}${zdist}` : ''}</span>`;
      }).join('')}</div></div>` : '';
    const tickets = (d && d.tickets) || [];
    const tkBadge = (a) => {
      if (!a || a === 'REST_LIMIT') return `<span style="color:var(--green); font-weight:800;">[REST LIMIT]</span>`;
      if (a === 'FILL_READY') return `<span style="color:var(--cyan-glow); font-weight:800;">[FILL READY]</span>`;
      return `<span style="color:var(--rose-light); font-weight:800;">[${esc(a.replace(/_/g, ' '))}]</span>`;
    };
    const ticketsHtml = tickets.length ? `<div style="margin-top:8px; padding-top:6px; border-top:1px dashed var(--border);">
      <div style="font-size:10.5px; font-weight:800; color:var(--green); margin-bottom:4px;">ARMED ORDER TICKETS (${tickets.length})</div>
      <div style="display:flex; flex-direction:column; gap:4px;">${tickets.map(t => `<div onclick="window.open('/research/${encodeURIComponent(t.ticker)}','_blank')" style="cursor:pointer; font-family:var(--font-mono); font-size:10.5px; padding:4px 8px; border:1px solid ${String(t.open_action || '').startsWith('CANCEL') ? 'rgba(244,63,94,0.45)' : 'rgba(16,185,129,0.28)'}; border-radius:5px; background:rgba(16,185,129,0.05);">${tkBadge(t.open_action)} <b>${esc(t.ticker)}</b> ${esc(t.side)} ${esc(t.qty || '')} sh (${esc(t.order_type)})${(t.rungs || []).length ? ` · ${esc(t.rungs.join(' / '))}` : (t.limit_price ? ` @ ${px(t.limit_price)}` : '')} · stop ${px(t.stop)} · T1 ${px(t.target_1)}${t.rr_at_limit ? ` · ${Number(t.rr_at_limit).toFixed(2)}R` : ''}${t.risk_usd ? ` · risk $${Number(t.risk_usd).toFixed(0)}` : ''}${t.live_price ? ` · mkt ${px(t.live_price)}` : ''}${t.premarket_vol ? ` · vol ${Number(t.premarket_vol).toLocaleString()}` : ''}</div>`).join('')}</div></div>` : '';
    const cross = (d && d.cross_assets) || [];
    const crossHtml = cross.length ? `<div style="display:flex; flex-wrap:wrap; gap:6px; margin-bottom:8px;">${cross.map(c => {
      const val = c.unit === 'bps' ? `${Number(c.price).toFixed(2)}%` : Number(c.price).toFixed(2);
      const chg = c.unit === 'bps'
        ? (c.change_bps !== null && c.change_bps !== undefined ? `<span style="color:${c.change_bps > 0 ? 'var(--rose-light)' : 'var(--green)'}; font-weight:700;">${c.change_bps > 0 ? '+' : ''}${Number(c.change_bps).toFixed(1)}bp</span>` : '–')
        : pct(c.change_pct);
      return `<span style="font-family:var(--font-mono); font-size:10.5px; padding:2px 7px; border:1px solid var(--border); border-radius:4px; background:var(--bg-main);"><b>${esc(c.label)}</b> ${val} ${chg}</span>`;
    }).join('')}</div>` : '';
    const heldTop = (d && d.held_top) || [];
    const scRisks = (d && d.short_call_risks) || [];
    const heldHtml = heldTop.length ? `<div style="margin-top:6px; font-family:var(--font-mono); font-size:10.5px; color:var(--text-dim);"><b style="color:var(--text-main);">OPEN BOOK RISK:</b> ${heldTop.slice(0, 4).map(h => {
      const pl = h.pl_pct !== null && h.pl_pct !== undefined ? ` (${h.pl_pct > 0 ? '+' : ''}${h.pl_pct}%)` : '';
      const sb = h.stop_buf_pct !== null && h.stop_buf_pct !== undefined ? ` · stop ${h.stop_buf_pct > 0 ? '' : ''}${h.stop_buf_pct}%` : '';
      const lots = h.lots > 1 ? ` [${h.lots} lots]` : '';
      return `<b>${esc(h.ticker)}</b> ${h.weight_pct != null ? `${h.weight_pct}%` : `$${Math.round(h.market_value || 0).toLocaleString()}`}${lots}${pl}${sb}`;
    }).join(' · ')}${scRisks.length ? ` · <span style="color:var(--rose-light); font-weight:800;">SHORT CALL NEAR STRIKE: ${scRisks.map(s => `${esc(s.ticker)} ${s.strike}C (${s.dist_to_strike_pct}%)`).join(', ')}</span>` : ''}</div>` : '';
    const earnHtml = earns.length ? `<div style="margin-top:8px; padding-top:6px; border-top:1px dashed var(--border); font-size:11px;">
      <b style="color:var(--amber, #f59e0b);">EARNINGS (NEXT 7D):</b> ${earns.map(e => `<b>${esc(e.ticker)}</b> (${esc(e.date)}, ${e.days_away === 0 ? 'TODAY' : e.days_away < 0 ? 'printed' : `in ${e.days_away}d`})`).join(' · ')}
    </div>` : '';
    const briefObj = (d && d.brief) || {};
    const briefRaw = String(briefObj.text || '').trim();
    const fmtBrief = (txt) => esc(txt)
      .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
      .replace(/`([^`]+)`/g, '<code style="font-family:var(--font-mono); font-size:10.5px;">$1</code>')
      .replace(/\n/g, '<br>');
    const briefBadge = briefObj.source === 'local_llm' ? 'LOCAL QWEN4'
      : (d && d.brief_generating ? 'UPDATING BRIEF...' : 'LIVE SUMMARY');
    const briefHtml = briefRaw ? `<div style="margin:6px 0 10px; padding:10px 12px; border-radius:6px; background:var(--bg-main); border:1px solid var(--border); font-size:12px; line-height:1.55; color:var(--text-main);">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:5px; font-size:10px; font-family:var(--font-mono); color:var(--text-dim);">
        <span><b>${esc(briefBadge)}</b>${briefObj.generated_at ? ` · ${esc(briefObj.generated_at)}` : ''}${briefObj.has_news ? ' · headlines included' : ''}</span>
        <button class="btn secondary" style="font-size:10px; padding:2px 8px;" onclick="AppDesk._refreshPremarket(true)">↻ Refresh Brief</button>
      </div>
      <div>${fmtBrief(briefRaw)}</div>
    </div>` : '';
    const tag = d.session_mode === 'PREMARKET' ? 'PRE-MARKET LIVE'
      : d.session_mode === 'RTH' ? 'LIVE SESSION LEVELS'
      : (d.is_premarket ? 'PRE-MARKET LIVE' : 'NEXT-OPEN LEVELS');
    return `<div class="station-card" style="padding:12px 18px; border-left:4px solid ${gaps.some(g => g.flag === 'GAP_THROUGH_STOP') ? 'var(--rose-light)' : 'var(--cyan-glow)'};">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:6px;">
        <div style="font-size:13px; font-weight:900; letter-spacing:0.7px;">PRE-MARKET GAME PLAN · ${tag}</div>
        <div style="font-family:var(--font-mono); font-size:10px; color:var(--text-dim);">Updated ${esc(d.generated_at || '')}${d.matrix_as_of ? ` · Walls ${esc(d.matrix_as_of)}` : ''}</div>
      </div>
      ${crossHtml}
      ${briefHtml}
      ${ticketsHtml}
      ${gapHtml}
      ${heldHtml}
      ${earnHtml}
      <details style="margin-top:8px;">
        <summary style="cursor:pointer; font-size:10.5px; font-weight:800; color:var(--text-dim); margin-bottom:6px;">KEY LEVELS TABLE (SPY / QQQ / IWM / SMH / SPX)</summary>
        <div style="overflow-x:auto;">
          <table style="width:100%; border-collapse:collapse; text-align:left;">
            <thead><tr style="font-size:9.5px; color:var(--text-dim); text-transform:uppercase; letter-spacing:0.5px;">
              <th style="padding:0 8px 4px 0;">Sym</th><th style="padding:0 8px 4px;">Spot / Gap</th><th style="padding:0 8px 4px;">PDL – PDH</th>
              <th style="padding:0 8px 4px;">1D Exp Move</th><th style="padding:0 8px 4px;">Flip</th><th style="padding:0 8px 4px;">Put / Call Wall</th>
              <th style="padding:0 8px 4px;">20E / 50S / 200S</th><th style="padding:0 0 4px 8px;">Gamma</th>
            </tr></thead>
            <tbody>${idxRows}</tbody>
          </table>
        </div>
      </details>
    </div>`;
  },

  _refreshPremarket(refreshBrief = false) {
    const el = document.getElementById('desk-premarket');
    if (!el) return;
    if (!refreshBrief && (Date.now() - (this._premarketAt || 0)) < 120000) return;
    this._premarketAt = Date.now();
    const qs = refreshBrief ? '?force=true&refresh_brief=true' : '';
    fetch(`/api/desk/premarket${qs}`).then(r => { if (!r.ok) throw new Error(r.status); return r.json(); }).then(d => {
      this._lastPremarketMode = (d && d.session_mode) || '';
      this._fillSide('desk-premarket', this.renderPremarket(d));
      if (d && d.brief_generating) setTimeout(() => { this._premarketAt = 0; this._refreshPremarket(false); }, 10000);
    }).catch(() => { this._premarketAt = 0; });
  },

  renderMacro(d) {
    const rel = (d && d.releases) || [];
    const spreads = (d && d.spreads) || [];
    const ox = (d && d.opex) || {};
    if (!rel.length && !spreads.length && !ox.date) return '';
    const money0 = (v) => `$${Math.round(v || 0).toLocaleString()}`;
    // Prompts are built from the flagged rows themselves and kept here, so no quote in a title can break an onclick.
    this._macroPrompts = [];
    const ask = (label, text, cls) => {
      this._macroPrompts.push(text);
      return `<button class="btn ${cls || 'secondary'}" style="font-size:10px; font-weight:800; padding:2px 9px;" onclick="AppChat.askPortfolioCopilot(AppDesk._macroPrompts[${this._macroPrompts.length - 1}])">💬 ${label}</button>`;
    };
    const titles = (r) => r.releases.map(x => `${x.title} (fcst ${x.forecast || 'n/a'}, prev ${x.previous || 'n/a'})`).join(', ');
    const legs = (r) => r.exposed.map(x => `${x.underlying} ${x.expiry} (${x.legs} leg${x.legs !== 1 ? 's' : ''})`).join('; ');
    const next = rel[0];
    const spreadHtml = spreads.map(s => {
      const name = `${s.underlying} ${s.expiry} ${s.long_strike}/${s.short_strike} ${s.type.toLowerCase()} spread x${s.qty}`;
      const prompt = `My ${name} risks ${money0(s.downside)} to make ${money0(s.upside)}${s.ratio ? ` (${s.ratio}:1)` : ''}. ` +
        (next ? `The next release is ${next.when}: ${titles(next)}. ` : 'No release is due in the next 48h. ') +
        'What has to happen for me to lose it, and should I close it now, at the open, or hold? Use my real book and no direction predictions.';
      return `<div style="padding:5px 0; border-top:1px dashed var(--border); font-size:11px; color:var(--rose-light); display:flex; gap:8px; align-items:center; flex-wrap:wrap;"><span><b>${name}:</b> risk ${money0(s.downside)} to make ${money0(s.upside)}${s.ratio ? ` (${s.ratio}:1)` : ''}. Closing removes the risk for the leftover gain.</span>${ask('Ask about this spread', prompt, 'danger')}</div>`;
    }).join('');
    const g = (r) => {
      const hot = r.exposed.length;
      const col = r.same_day ? 'var(--rose-light)' : (hot ? 'var(--amber, #f59e0b)' : 'var(--text-dim)');
      const items = r.releases.map(x => {
        const tag = x.impact === 'High' ? '<b style="color:var(--rose-light);">[HIGH]</b> ' : '';
        const nums = x.actual
          ? ` (act <b>${x.actual}</b>, fcst ${x.forecast || '–'}, prev ${x.previous || '–'})`
          : (x.forecast || x.previous ? ` (fcst ${x.forecast || '–'}, prev ${x.previous || '–'})` : '');
        return `${tag}${x.title}${nums}`;
      }).join(' · ');
      const ex = hot ? `<div style="margin-top:3px; font-size:11px; color:${col};"><b>${r.same_day ? 'Your options expire that day' : 'Your options expire within a week'}:</b> ${r.exposed.map(x => `${x.underlying} ${x.expiry} (${x.legs} leg${x.legs !== 1 ? 's' : ''})`).join('; ')}. ${r.pre_open ? 'Prints before the open; you can only react from 9:30 ET.' : ''}</div>` : '';
      const pb = (r.playbook || []).map(x => `<div style="font-size:10px; color:var(--text-dim);"><b>${x.release}</b> · ${x.hot} ${x.cool}</div>`).join('');
      const plan = r.same_day ? `<div style="margin-top:3px; font-size:11px;"><b>Plan:</b> check futures before the open; the print lands first and you can only act from 9:30 ET. Decide hold or close before then.</div>` : '';
      const whenSub = r.hours <= 0 ? 'printed' : `in ${r.hours}h`;
      const prompt = `${r.when} (in ${r.hours}h): ${titles(r)}. ` +
        (hot ? `My open options exposed: ${legs(r)}${r.same_day ? ', expiring that day' : ''}. ` : 'None of my open options expire near it. ') +
        'Using my real book, give the dollar impact on my positions if it prints hot, in line, or cool' + (hot ? ', and whether to hold or close the exposed options before it' : '') + '. No direction predictions.';
      return `<div style="padding:5px 0; border-top:1px dashed var(--border);"><div style="font-size:11px; display:flex; gap:8px; align-items:center; flex-wrap:wrap;"><span><b style="font-family:var(--font-mono);">${r.when}</b> · ${whenSub}</span>${ask('Ask about this release', prompt)}</div><div style="font-size:11px; color:var(--text-dim);">${items}</div>${pb}${ex}${plan}</div>`;
    };
    let opexHtml = '';
    if (ox.date) {
      const when = ox.days === 0 ? 'TODAY' : (ox.days === 1 ? 'TOMORROW' : `in ${ox.days} days`);
      const legTxt = (ox.legs || []).map(l => `${l.underlying} ${l.strike || ''} ${(l.type || '').toLowerCase()} x${l.qty}`).join('; ');
      const prompt = `${ox.quarterly ? 'Quarterly' : 'Monthly'} opex is ${when} (${ox.date}). ` +
        (legTxt ? `My legs expiring that day: ${legTxt}. ` : 'None of my open options expire that day. ') +
        'Using my real book, how far is each from the nearest round strike, and should I hold, close or roll before the close? Timing and exposure only, no direction predictions.';
      opexHtml = `<div style="padding:5px 0; border-top:1px dashed var(--border); font-size:11px; display:flex; gap:8px; align-items:center; flex-wrap:wrap; color:${ox.legs && ox.legs.length ? 'var(--rose-light)' : 'var(--amber, #f59e0b)'};"><span><b>${ox.quarterly ? 'QUARTERLY' : 'MONTHLY'} OPEX ${when} (${ox.date}):</b> ${legTxt ? `your legs expire: ${legTxt}` : 'no open option expires that day'}. Pinning near round strikes is possible; not a measured edge.</span>${ask('Ask about opex', prompt, ox.legs && ox.legs.length ? 'danger' : 'secondary')}</div>`;
    }
    return `<div class="station-card" style="padding:12px 18px; border-left:4px solid ${rel.some(r => r.same_day) || (ox.legs && ox.legs.length) ? 'var(--rose-light)' : 'var(--cyan-glow)'};"><div style="font-size:13px; font-weight:900; letter-spacing:0.7px; margin-bottom:4px;">ECONOMIC DATA · THIS WEEK · RISK CHECK <span style="font-size:10px; font-weight:400; color:var(--text-dim);">(reading guide is policy, not a forecast)</span></div>${opexHtml}${spreadHtml}${rel.map(g).join('')}</div>`;
  },

  _refreshMacro() {
    const el = document.getElementById('desk-macro');
    if (!el || (Date.now() - (this._macroAt || 0)) < 300000) return;
    this._macroAt = Date.now();
    fetch('/api/desk/macro').then(r => r.json()).then(d => this._fillSide('desk-macro', this.renderMacro(d))).catch(() => {});
  },

  _refreshDeployPlan() {
    const el = document.getElementById('desk-deploy-plan');
    if (!el || (Date.now() - (this._deployPlanAt || 0)) < 60000) return;
    this._deployPlanAt = Date.now();
    fetch('/api/desk/deploy-plan').then(r => r.json()).then(p => this._fillSide('desk-deploy-plan', this.renderDeployPlan(p))).catch(() => {});
  },

  renderRegimeLane(d) {
    const l = (d && d.lane) || {};
    const p = d && d.protection;
    if (!l.available && !p) return '';
    const z = l.available && l.lanes ? l.lanes.ZONE_RR : null;
    const lane = l.available ? `<div style="font-size:11px;"><b>Breadth ${l.advancing_pct}% advancing · ${l.quintile}</b>${z ? ` · zone R:R lane here ${z.r_rel > 0 ? '+' : ''}${z.r_rel}R (n=${z.n})` : ''}
      <div style="font-size:10px; color:var(--text-dim);">${l.note}</div></div>` : '';
    const prot = p ? `<div style="margin-top:6px; font-size:11px;"><b style="color:var(--amber);">Event risk on your book:</b> ${p.events.join(' · ')}<br>${p.idea}
      <div style="font-size:10px; color:var(--text-dim);">${p.note}</div></div>` : '';
    return `<div class="station-card" style="padding:10px 16px;">${lane}${prot}</div>`;
  },

  _refreshRegimeLane() {
    const el = document.getElementById('desk-regime-lane');
    if (!el || (Date.now() - (this._regimeLaneAt || 0)) < 300000) return;
    this._regimeLaneAt = Date.now();
    fetch('/api/desk/regime-lane').then(r => r.json()).then(d => this._fillSide('desk-regime-lane', this.renderRegimeLane(d))).catch(() => {});
  },

  renderThesis(d) {
    const rows = (d && d.theses) || [];
    if (!rows.length) return '';
    const sm = d.summary || {};
    const pct = (v) => (v === null || v === undefined) ? '–' : `${v > 0 ? '+' : ''}${v}%`;
    const tone = (st) => st === 'BROKEN' ? 'var(--rose-light)' : 'var(--green)';
    const body = rows.map(r => `<tr><td><b>${r.ticker}</b></td><td style="color:${tone(r.status)}">${r.status}${r.broken_reason ? ' · ' + r.broken_reason : ''}</td>
      <td>${r.invalidation_px ? r.invalidation_px.toFixed(2) : '–'}</td><td>${r.tranches}/3</td><td>${pct(r.paper_pnl_pct)}</td>
      <td>${r.last_verdict || '–'} ${r.last_update ? '(' + r.last_update + ')' : ''}</td></tr>`).join('');
    const sc = (sm.scored || {});
    const scored = Object.keys(sc).map(h => `${h}d n=${sc[h].n}${sc[h].mean_excess_pct === null ? '' : ' ' + pct(sc[h].mean_excess_pct) + ' vs SPY'}`).join(' · ');
    return `<details class="station-card" style="padding:10px 16px;"><summary style="cursor:pointer; font-size:12px; font-weight:800;">📒 THESIS LEDGER (paper) · ${sm.active || 0} active · ${sm.broken || 0} broken · ${sm.tranches || 0} tranches</summary>
      <div style="font-size:10px; color:var(--text-dim); margin:6px 0;">${scored} · ${sm.note || ''}</div>
      <table style="width:100%; font-size:11px; font-family:var(--font-mono);"><tr style="color:var(--text-dim)"><th align="left">Name</th><th align="left">Status</th><th align="left">Invalidation</th><th align="left">Tranches</th><th align="left">Paper P/L</th><th align="left">Last research</th></tr>${body}</table></details>`;
  },

  _refreshThesis() {
    const el = document.getElementById('desk-thesis');
    if (!el || (Date.now() - (this._thesisAt || 0)) < 300000) return;
    this._thesisAt = Date.now();
    fetch('/api/desk/thesis-ledger').then(r => r.json()).then(d => this._fillSide('desk-thesis', this.renderThesis(d))).catch(() => {});
  },

  renderBatSignal(panel) {
    const bat = (panel && panel.bat_signal) || {};
    if (!bat || !bat.action) return '';
    const tones = {
      green: { bg: 'rgba(16,185,129,0.09)', border: 'rgba(16,185,129,0.45)', fg: 'var(--green)' },
      amber: { bg: 'rgba(245,158,11,0.09)', border: 'rgba(245,158,11,0.45)', fg: 'var(--amber)' },
      rose: { bg: 'rgba(220,38,38,0.09)', border: 'rgba(220,38,38,0.45)', fg: 'var(--rose-light)' },
      cyan: { bg: 'rgba(6,182,212,0.09)', border: 'rgba(6,182,212,0.45)', fg: 'var(--cyan-glow)' },
    };
    const t = tones[bat.tone] || tones.amber;
    const c = bat.counts || {};
    const chip = (label, val, tone) => `<span style="display:inline-flex; align-items:center; gap:4px; background:var(--bg-main); border:1px solid var(--border); border-radius:5px; padding:3px 8px; font-size:10px; font-family:var(--font-mono);"><b style="color:${tone || 'var(--text-main)'}; font-size:12px;">${val}</b>${label}</span>`;

    return `
    <div class="station-card" style="padding:14px 18px; border-left:4px solid ${t.fg}; background:linear-gradient(90deg, ${t.bg} 0%, var(--bg-surface) 60%);">
      <div style="display:flex; align-items:flex-start; justify-content:space-between; gap:16px; flex-wrap:wrap;">
        <div style="flex:1 1 380px; min-width:0;">
          <div style="display:flex; align-items:center; gap:9px; margin-bottom:6px;">
            <span style="font-size:17px;">🦇</span>
            <span style="font-size:13.5px; font-weight:900; letter-spacing:0.7px; color:var(--text-main);">TODAY'S BAT SIGNAL</span>
            <span style="font-size:9px; font-family:var(--font-mono); color:var(--text-dim);">deterministic · ${panel.as_of_et || ''}</span>
          </div>
          <div style="font-size:17px; font-weight:900; font-family:var(--font-display); color:${t.fg}; letter-spacing:0.4px; margin-bottom:5px;">→ ${bat.action}</div>
          <div style="font-size:12px; color:var(--text-muted); line-height:1.5; max-width:720px;">${bat.why || ''}</div>
          ${bat.size ? `<div style="margin-top:6px; font-size:11px; font-weight:800; color:var(--text-main);">Suggested sizing: <span style="font-family:var(--font-mono);">${bat.size}</span></div>` : ''}
        </div>
        <div style="flex:0 1 260px; min-width:200px;">
          <div style="font-size:9px; font-weight:900; letter-spacing:0.7px; color:var(--text-dim); margin-bottom:6px;">WHY (LIVE COUNTS)</div>
          <div style="display:flex; flex-wrap:wrap; gap:5px;">
            ${chip('in zone', c.in_zone || 0, 'var(--green)')}
            ${chip('coiling', c.coiling || 0, 'var(--amber)')}
            ${chip('held & in zone', c.held_in_zone || 0, 'var(--cyan-glow)')}
            ${chip('earnings blackout', c.earnings_blackout || 0, (c.earnings_blackout ? 'var(--rose-light)' : undefined))}
            ${chip('open monitored', c.open_positions || 0)}
          </div>
          ${bat.headline ? `<div style="margin-top:8px; font-size:10px; font-family:var(--font-mono); color:var(--text-dim); line-height:1.5;">${bat.headline}</div>` : ''}
          <button class="btn" style="margin-top:9px; width:100%; font-size:10.5px; font-weight:800; justify-content:center;" onclick="AppChat.askRevChat('Give me my bat signal for right now: the posture you would take, why, and the exact per-position actions for my book.')">💬 Ask the copilot to act on this</button>
        </div>
      </div>
    </div>`;
  },

  renderRadarAndCalibration(panel) {
    // Null holes in event_radar used to throw here, and because the radar block is memoised the
    // whole desk then froze on the next poll with nothing shown to the user.
    const radar = this._list(panel.event_radar);
    const calib = panel.calibration || {};
    const real = calib.real || {};
    const model = calib.model || {};
    const paper = calib.paper || {};
    const cov = calib.coverage || {};
    const split = calib.pool_split || {};

    const radarCards = radar.map(m => {
      const up = (m.chg_pct || 0) >= 0;
      const tone = up ? 'var(--green)' : 'var(--rose-light)';
      const exp = m.exposure || null;
      const imp = m.est_book_impact || 0;
      return `
      <div style="background:var(--bg-main); border:1px solid var(--border); border-left:4px solid ${m.held ? 'var(--cyan-glow)' : 'var(--border-subtle)'}; border-radius:8px; padding:12px 14px;">
        <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:10px; flex-wrap:wrap;">
          <div style="display:flex; align-items:center; gap:8px;">
            <b style="font-family:var(--font-mono); font-size:14px; color:var(--cyan-glow);">${m.ticker}</b>
            <b style="font-family:var(--font-display); font-size:16px; color:${tone};">${up ? '+' : ''}${m.chg_pct}%</b>
            <span style="font-size:9px; font-family:var(--font-mono); color:var(--text-dim);">$${m.price} · vol ${(m.volume || 0).toLocaleString()}</span>
            ${m.held ? '<span class="pill green" style="font-size:8.5px; padding:1px 6px;">YOU HOLD THIS</span>' : ''}
            ${m.on_board ? '<span class="pill cyan" style="font-size:8.5px; padding:1px 6px;">ON BOARD</span>' : ''}
          </div>
          <button class="btn secondary" style="font-size:9.5px; padding:2px 8px;" onclick="AppChat.askRevChat('${m.ticker}$')">Ask about ${m.ticker}</button>
        </div>
        <div style="margin-top:7px; font-size:11.5px; color:var(--text-muted); line-height:1.5;">
          <b style="color:var(--text-main);">Cause:</b> ${m.cause || 'unknown'}
        </div>
        ${exp ? `<div style="margin-top:6px; font-size:11px; font-family:var(--font-mono); color:var(--cyan-glow);">Your leg: ${exp.contract || exp.symbol || ''} · ${parseFloat(exp.quantity || 0).toFixed(2)} ${exp.asset_type === 'OPTION' ? 'ct' : 'sh'} · MV $${parseFloat(exp.market_value || 0).toLocaleString('en-US', { maximumFractionDigits: 0 })} · Unreal ${parseFloat(exp.unrealized_pnl || 0) >= 0 ? '+' : '-'}$${Math.abs(parseFloat(exp.unrealized_pnl || 0)).toLocaleString('en-US', { maximumFractionDigits: 0 })}</div>
        <div style="margin-top:3px; font-size:11px; font-weight:800; color:${imp >= 0 ? 'var(--green)' : 'var(--rose-light)'};">Estimated book impact of this move: ${imp >= 0 ? '+' : '-'}$${Math.abs(imp).toLocaleString('en-US', { maximumFractionDigits: 0 })}</div>` : ''}
        <div style="margin-top:7px; font-size:11px; color:var(--text-main); line-height:1.5;"><b>Stance:</b> ${m.stance}</div>
      </div>`;
    }).join('');

    const unmeasured = (calib.unmeasured_lanes || []).map(u => `
      <div style="display:flex; align-items:center; gap:8px; font-size:10.5px; font-family:var(--font-mono);">
        <b style="color:var(--purple-light);">${u.rule}</b>
        <div style="flex:1 1 120px; height:6px; background:var(--bg-subtle); border-radius:3px; overflow:hidden;">
          <div style="width:${Math.min(100, (u.observations / u.required) * 100).toFixed(0)}%; height:100%; background:var(--purple);"></div>
        </div>
        <span style="color:var(--text-muted);">${u.observations}/${u.required} obs</span>
      </div>`).join('');

    const stat = (label, val, tone, sub) => `<div style="background:var(--bg-main); border:1px solid var(--border); border-radius:7px; padding:8px 11px; min-width:100px;">
      <div style="font-size:8.5px; font-weight:900; letter-spacing:0.6px; color:var(--text-dim);">${label}</div>
      <div style="font-size:17px; font-weight:900; font-family:var(--font-display); color:${tone || 'var(--text-main)'}; line-height:1.15;">${val}</div>
      ${sub ? `<div style="font-size:8.5px; color:var(--text-dim); font-family:var(--font-mono); margin-top:1px;">${sub}</div>` : ''}
    </div>`;

    const poolStats = (s, tone) => `
      <div style="display:flex; gap:7px; flex-wrap:wrap; margin-bottom:9px;">
        ${stat('SCORED', (s.scored || 0) + (s.unmeasured ? ` / ${s.scored + s.unmeasured}` : ''), 'var(--text-main)', 'unmeasured excluded')}
        ${stat('WIN RATE', s.win_rate_pct !== null && s.win_rate_pct !== undefined ? Number(s.win_rate_pct).toFixed(0) + '%' : '–', tone)}
        ${stat('BREAKEVEN', s.breakeven_win_rate_pct !== null && s.breakeven_win_rate_pct !== undefined ? Number(s.breakeven_win_rate_pct).toFixed(0) + '%' : '–', 'var(--text-dim)', 'from payoff ratio')}
        ${stat('PROFIT FACTOR', s.profit_factor !== null && s.profit_factor !== undefined ? Number(s.profit_factor).toFixed(2) : '–', s.profit_factor >= 1.2 ? 'var(--green)' : 'var(--rose-light)')}
        ${stat('EXPECTANCY', s.expectancy !== null && s.expectancy !== undefined ? (s.expectancy >= 0 ? '+' : '') + Number(s.expectancy).toFixed(2) + 'R' : '–', (s.expectancy || 0) >= 0.2 ? 'var(--green)' : 'var(--rose-light)')}
        ${stat('TOTAL REALIZED', s.total_realized_r !== null && s.total_realized_r !== undefined ? (s.total_realized_r >= 0 ? '+' : '') + Number(s.total_realized_r).toFixed(1) + 'R' : '–', (s.total_realized_r || 0) >= 0 ? 'var(--green)' : 'var(--rose-light)')}
      </div>`;

    const covWarn = (cov.available && cov.closed_total) ? `
      <div style="background:rgba(245,158,11,0.07); border:1px solid rgba(245,158,11,0.35); border-radius:7px; padding:9px 12px; margin-bottom:11px;">
        <div style="font-size:9.5px; font-weight:900; letter-spacing:0.6px; color:var(--amber); margin-bottom:4px;">⚠️ DATA QUALITY — READ THE WIN RATE WITH THIS</div>
        <div style="font-size:11px; color:var(--text-muted); line-height:1.55;">
          Of <b style="color:var(--text-main);">${cov.closed_total}</b> closed trades, only <b style="color:var(--amber);">${cov.with_exit_price} (${cov.exit_coverage_pct}%)</b> recorded an exit price and <b style="color:var(--amber);">${cov.stop_coverage_pct}%</b> a stop level. A trade without a stop cannot produce an R multiple, so it is counted as <b>unmeasured</b> — never as breakeven.
          ${(cov.worst_months || []).map(w => `<div style="margin-top:4px; font-family:var(--font-mono); font-size:10px;">• ${w.mon}: ${w.missing_exit}/${w.n} closed trades missing an exit price</div>`).join('')}
        </div>
      </div>` : '';

    return `
    <div style="display:flex; flex-direction:column; gap:16px;">
      <div class="station-card" style="padding:14px 18px;">
        <div style="display:flex; align-items:center; gap:8px; margin-bottom:10px;">
          <span style="font-size:15px;">📡</span>
          <span style="font-size:13px; font-weight:900; letter-spacing:0.5px;">EVENT RADAR — DRASTIC MOVERS vs YOUR BOOK</span>
          <span style="font-size:9px; color:var(--text-dim); font-family:var(--font-mono);">≥5% moves, joined to cause and exposure</span>
        </div>
        ${radar.length ? `<div style="display:grid; grid-template-columns:repeat(auto-fill, minmax(430px, 1fr)); gap:10px;">${radarCards}</div>` :
          `<div style="padding:18px; text-align:center; color:var(--text-muted); font-size:11.5px; background:var(--bg-main); border:1px dashed var(--border); border-radius:8px;">No drastic (≥5%) movers in the tracked universe right now. The radar populates automatically when something breaks.</div>`}
      </div>

      <div class="station-card" style="padding:14px 18px;">
        <div style="display:flex; align-items:center; gap:8px; margin-bottom:10px; flex-wrap:wrap;">
          <span style="font-size:15px;">🎓</span>
          <span style="font-size:13px; font-weight:900; letter-spacing:0.5px;">CALIBRATION — WHAT HAS ACTUALLY WORKED FOR YOU</span>
          <button class="btn secondary" style="margin-left:auto; font-size:9.5px; padding:3px 9px;" onclick="AppChat.askRevChat('Given my real-trade calibration, which of todays setups should I take and which should I skip, and why?')">💬 Apply this to today</button>
        </div>

        ${covWarn}

        <div style="display:flex; gap:10px; flex-wrap:wrap; margin-bottom:12px;">
          <div style="flex:1 1 300px; min-width:270px; background:var(--bg-subtle); border:1px solid var(--border); border-left:3px solid var(--emerald); border-radius:0 8px 8px 0; padding:9px 12px;">
            <div style="display:flex; align-items:center; gap:7px; margin-bottom:7px; flex-wrap:wrap;">
              <b style="font-size:10.5px; letter-spacing:0.5px; color:var(--emerald-light);">📄 PAPER · 100 SHARES AT THESIS SPOT</b>
              <span style="font-size:9px; color:var(--text-dim); font-family:var(--font-mono);">${paper.open || 0} live · ${(paper.aggregate || {}).resolved || 0} resolved</span>
            </div>
            ${(paper.aggregate || {}).resolved ? `
            ${poolStats(paper.aggregate || {}, 'var(--emerald-light)')}
            <div style="display:flex; gap:7px; flex-wrap:wrap; margin-bottom:9px;">
              ${stat('THESIS CORRECT', ((paper.aggregate || {}).thesis_correct_rate_pct !== null && (paper.aggregate || {}).thesis_correct_rate_pct !== undefined ? Number((paper.aggregate || {}).thesis_correct_rate_pct).toFixed(0) + '%' : '–'), 'var(--emerald-light)', 'reached T1')}
              ${stat('TARGET HIT', (paper.aggregate || {}).target_hit || 0, 'var(--green)')}
              ${stat('STOP HIT', (paper.aggregate || {}).stop_hit || 0, 'var(--rose-light)')}
              ${stat('MFE / MAE', `${(paper.aggregate || {}).avg_mfe_pct !== null && (paper.aggregate || {}).avg_mfe_pct !== undefined ? Number((paper.aggregate || {}).avg_mfe_pct).toFixed(1) : '–'}% / ${(paper.aggregate || {}).avg_mae_pct !== null && (paper.aggregate || {}).avg_mae_pct !== undefined ? Number((paper.aggregate || {}).avg_mae_pct).toFixed(1) : '–'}%`, 'var(--text-main)', 'max fav / adv')}
            </div>
            <div style="font-size:9.5px; color:var(--text-dim); line-height:1.5;">A deterministic 100-share position opened at the spot captured when the thesis was generated, then walked forward on real daily bars (next-open fill, stop-first ambiguity) until the thesis resolved. This is the <b style="color:var(--text-muted)">screen's own hit rate</b>, independent of how you executed.</div>
            ` : `<div style="font-size:11px; color:var(--text-muted);">${(paper.open || 0)} paper position(s) still carrying forward — no thesis has resolved yet, so the hit rate is not yet measurable.</div>`}
          </div>

          <div style="flex:1 1 300px; min-width:270px; background:var(--bg-subtle); border:1px solid var(--border); border-left:3px solid var(--cyan-glow); border-radius:0 8px 8px 0; padding:9px 12px;">
            <div style="display:flex; align-items:center; gap:7px; margin-bottom:7px; flex-wrap:wrap;">
              <b style="font-size:10.5px; letter-spacing:0.5px; color:var(--cyan-glow);">🟢 REAL TRADES</b>
              <span style="font-size:9px; color:var(--text-dim); font-family:var(--font-mono);">${split.real_rows || 0} rows — what the tracker actually opened/closed</span>
            </div>
            ${real.scored ? poolStats(real) : `<div style="font-size:11px; color:var(--text-muted);">No measurable real trades yet — they need both an exit price and a stop level.</div>`}
          </div>

          <div style="flex:1 1 300px; min-width:270px; background:var(--bg-subtle); border:1px solid var(--border); border-left:3px solid var(--purple); border-radius:0 8px 8px 0; padding:9px 12px;">
            <div style="display:flex; align-items:center; gap:7px; margin-bottom:7px; flex-wrap:wrap;">
              <b style="font-size:10.5px; letter-spacing:0.5px; color:var(--purple-light);">🟣 MODEL (SIMULATED)</b>
              <span style="font-size:9px; color:var(--text-dim); font-family:var(--font-mono);">${split.model_rows || 0} rows — bar-walk backtest on suggested setups</span>
            </div>
            ${model.scored ? poolStats(model) : `<div style="font-size:11px; color:var(--text-muted);">No simulated outcomes on record.</div>`}
            <div style="font-size:9.5px; color:var(--text-dim); line-height:1.5;">Shown for reference only. A backtest with perfect fills is not evidence about your live execution — do not size from this pool.</div>
          </div>
        </div>

        ${((paper.recent || []).length) ? `
        <div style="margin-bottom:11px;">
          <div style="font-size:9px; font-weight:900; letter-spacing:0.6px; color:var(--text-dim); margin-bottom:6px;">RECENTLY RESOLVED PAPER THESES (100 shares from the thesis spot)</div>
          <div style="display:flex; flex-direction:column; gap:4px;">
            ${paper.recent.slice(0, 6).map(r => `
              <div style="display:flex; align-items:center; gap:9px; font-size:10.5px; font-family:var(--font-mono); background:var(--bg-main); border:1px solid var(--border); border-radius:6px; padding:5px 9px; flex-wrap:wrap;">
                <b style="color:var(--cyan-glow); min-width:48px;">${r.ticker}</b>
                <span style="color:var(--text-dim);">${r.side}</span>
                <span>thesis $${Number(r.thesis_spot || 0).toFixed(2)} → exit $${Number(r.exit_spot || 0).toFixed(2)}</span>
                <b style="color:${(r.pnl_dollars || 0) >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${(r.pnl_dollars || 0) >= 0 ? '+' : ''}$${Number(r.pnl_dollars || 0).toFixed(0)}</b>
                <span style="color:var(--text-dim);">${r.r_multiple !== null && r.r_multiple !== undefined ? Number(r.r_multiple).toFixed(2) + 'R' : '–'}</span>
                <span style="padding:1px 6px; border-radius:3px; font-size:9px; font-weight:800; background:${r.outcome === 'TARGET_HIT' ? 'rgba(16,185,129,0.16)' : 'rgba(244,63,94,0.16)'}; color:${r.outcome === 'TARGET_HIT' ? 'var(--green)' : 'var(--rose-light)'};">${r.outcome}</span>
                <span style="margin-left:auto; color:var(--text-dim); font-size:9px;">${r.created_date} → ${r.resolved_at}</span>
              </div>`).join('')}
          </div>
        </div>` : ''}

        ${(calib.reasoning || []).length ? `
        <div style="background:var(--bg-subtle); border:1px solid var(--border); border-left:3px solid var(--purple); border-radius:0 7px 7px 0; padding:9px 12px;">
          <div style="font-size:9px; font-weight:900; letter-spacing:0.6px; color:var(--purple-light); margin-bottom:5px;">WHAT THIS MEANS FOR YOUR NEXT TRADE</div>
          ${calib.reasoning.map(r => `<div style="font-size:11.5px; color:var(--text-muted); line-height:1.55; margin-bottom:4px;">• ${r}</div>`).join('')}
        </div>` : ''}

        ${unmeasured ? `
        <div style="margin-top:11px;">
          <div style="font-size:9px; font-weight:900; letter-spacing:0.6px; color:var(--text-dim); margin-bottom:6px;">FORWARD-LOG LANES — ACCUMULATING OBSERVATIONS BEFORE ANY EDGE CLAIM (n≥200 required)</div>
          <div style="display:flex; flex-direction:column; gap:5px;">${unmeasured}</div>
        </div>` : ''}
      </div>
    </div>`;
  },

  _etfFlowData: null,
  _isFetchingEtfFlow: false,

  async fetchEtfFlowNow(force = true) {
    if (this._isFetchingEtfFlow) return;
    this._isFetchingEtfFlow = true;
    const btns = document.querySelectorAll ? document.querySelectorAll('.btn-fetch-etf-flow, #btn-fetch-etf-flow') : [];
    btns.forEach(b => b.innerHTML = '⏳ Fetching Option Chains...');
    const qs = force ? '?force=true' : '';

    try {
      let matrix = null;
      try {
        const res = await window.AppApi.request(`/api/desk/etf-flow${qs}`, { timeoutMs: 25000 });
        if (res && res.matrix) matrix = res.matrix;
      } catch (e) {
        console.warn('Dedicated /api/desk/etf-flow fetch attempt:', e);
      }

      if (!matrix) {
        try {
          const res2 = await window.AppApi.request(`/api/etf-flow${qs}`, { timeoutMs: 25000 });
          if (res2 && res2.matrix) matrix = res2.matrix;
        } catch (e2) {
          console.warn('Fallback /api/etf-flow fetch attempt:', e2);
        }
      }

      if (matrix) {
        this._etfFlowData = matrix;
        if (this._lastTodayData) this._lastTodayData.etf_flow = matrix;
        const cont = document.getElementById('desk-macro-flow');
        if (cont) cont.innerHTML = this.renderEtfFlowBar(matrix);
        const subCont = document.getElementById('subtab-flow-container');
        if (subCont) subCont.innerHTML = this.renderEtfFlowTab(matrix);
        const subPill = document.getElementById('subtab-regime-flow');
        if (subPill) subPill.innerText = this.formatRegimeLabel(matrix, true);
      }
    } finally {
      this._isFetchingEtfFlow = false;
      const b2 = document.querySelectorAll ? document.querySelectorAll('.btn-fetch-etf-flow, #btn-fetch-etf-flow') : [];
      b2.forEach(b => b.innerHTML = '🔄 Refresh Flow');
    }
  },

  _currentOptionsFlowTicker: 'SPY',
  _currentOptionsFlowData: null,
  _optionsFlowFilter: 'ALL',
  _optionsFlowSearchText: '',

  setOptionsFlowSearch(text) {
    this._optionsFlowSearchText = text || '';
    const activeEl = document.getElementById('of-tape-search-input');
    const hasFocus = activeEl && document.activeElement === activeEl;
    const selStart = hasFocus ? activeEl.selectionStart : null;
    const selEnd = hasFocus ? activeEl.selectionEnd : null;

    if (this._currentOptionsFlowData) {
      this._drawDedicatedOptionsFlow(this._currentOptionsFlowData);
    }

    if (hasFocus) {
      const newEl = document.getElementById('of-tape-search-input');
      if (newEl) {
        newEl.focus();
        if (selStart !== null && selEnd !== null) {
          try { newEl.setSelectionRange(selStart, selEnd); } catch (_) {}
        }
      }
    }
  },

  handleOptionsFlowClick(event, ticker) {
    const sym = (ticker || this._currentOptionsFlowTicker || 'SPY').toUpperCase().trim();
    // Native Ctrl/Cmd/Shift/Middle click: allow browser default to open /options-flow/{sym} in a new tab
    if (event && (event.ctrlKey || event.metaKey || event.shiftKey || event.button === 1)) {
      return true;
    }
    if (event && typeof event.preventDefault === 'function') {
      event.preventDefault();
    }
    this.openOptionsFlowModal(sym);
    return false;
  },

  async openOptionsFlowModal(ticker, forceRefresh = false) {
    const sym = (ticker || this._currentOptionsFlowTicker || 'SPY').toUpperCase().trim();
    this._currentOptionsFlowTicker = sym;
    if (window.AppChat && typeof window.AppChat.setRevChatFocus === 'function') {
      window.AppChat.setRevChatFocus(sym);
    }

    const modal = document.getElementById('options-flow-modal');
    if (!modal) {
      if (window.AppSwing && typeof window.AppSwing.openReportModal === 'function') {
        window.AppSwing.openReportModal(null, sym, 'flow');
      }
      return;
    }

    modal.style.display = 'flex';
    const tickerEl = document.getElementById('of-modal-ticker');
    if (tickerEl) tickerEl.textContent = sym;
    const tabLink = document.getElementById('of-modal-open-tab');
    if (tabLink) {
      tabLink.href = `/options-flow/${sym}`;
      tabLink.title = `Open ${sym} in dedicated page / new tab (Ctrl/Cmd+Click)`;
    }

    this.loadIndexPrices();
    this._startIndexPricesPolling();

    const bodyEl = document.getElementById('options-flow-modal-body');
    if (bodyEl) {
      bodyEl.innerHTML = `
        <div style="padding:48px 20px; text-align:center; color:#94a3b8; font-family:var(--font-mono, monospace);">
          <div style="font-size:32px; margin-bottom:12px; display:inline-block; animation:pulse 1.5s infinite;">🔥</div>
          <div style="font-size:15px; font-weight:800; color:#f8fafc;">Querying Schwab Option Chains for $${sym}...</div>
          <div style="font-size:12px; margin-top:6px; color:#64748b;">Loading session volumes, prior-session open interest &amp; the surfaced tape</div>
        </div>
      `;
    }

    try {
      let data = null;
      if (window.AppApi && typeof window.AppApi.getOptionsFlow === 'function') {
        data = await window.AppApi.getOptionsFlow(sym, forceRefresh);
      } else {
        const url = `/api/options-flow/${encodeURIComponent(sym)}${forceRefresh ? '?refresh=true' : ''}`;
        const res = await fetch(url);
        if (!res.ok) throw new Error(`HTTP ${res.status}: Failed to fetch options flow`);
        data = await res.json();
      }
      if (!data || data.status === 'error') {
        if (bodyEl) {
          bodyEl.innerHTML = `
            <div style="padding:24px; background:rgba(239,68,68,0.1); border:1px solid rgba(239,68,68,0.3); border-radius:8px; text-align:center;">
              <div style="font-weight:800; color:#f87171; font-size:15px; margin-bottom:8px;">⚠️ Options Flow Notice</div>
              <p style="font-size:13px; color:#cbd5e1; max-width:500px; margin:0 auto 12px; line-height:1.5;">${data ? data.error : 'Could not retrieve option chain.'}</p>
              <button class="btn secondary" onclick="AppDesk.openOptionsFlowModal('${sym}', true)" style="font-weight:700;">🔄 Retry Schwab Query</button>
            </div>
          `;
        }
        return;
      }
      this._currentOptionsFlowData = data;
      this._drawDedicatedOptionsFlow(data, bodyEl);
    } catch (e) {
      if (bodyEl) {
        bodyEl.innerHTML = `<div style="padding:24px; color:#f87171; text-align:center;"><strong>Error:</strong> ${e.message}</div>`;
      }
    }
  },

  async loadStandaloneOptionsFlow(ticker, forceRefresh = false) {
    let sym = (ticker || '').toUpperCase().trim();
    if (!sym) {
      const pathParts = window.location.pathname.split('/').filter(Boolean);
      if (pathParts.length >= 2 && (pathParts[0] === 'options-flow' || pathParts[0] === 'flow')) {
        sym = pathParts[1].toUpperCase();
      } else {
        const urlParams = new URLSearchParams(window.location.search);
        sym = (urlParams.get('ticker') || 'SPY').toUpperCase();
      }
    }
    this._currentOptionsFlowTicker = sym;
    if (window.AppChat && typeof window.AppChat.setRevChatFocus === 'function') {
      window.AppChat.setRevChatFocus(sym);
    }

    const tickerEl = document.getElementById('of-page-ticker');
    if (tickerEl) tickerEl.textContent = sym;
    const inputEl = document.getElementById('of-page-custom-ticker');
    if (inputEl) inputEl.value = sym;

    // Reset spot and change pill immediately so prior ticker data doesn't linger
    const spotEl = document.getElementById('of-page-spot');
    const spotChgEl = document.getElementById('of-page-spot-chg');
    if (spotEl) {
      spotEl.textContent = '';
      spotEl.style.display = 'none';
    }
    if (spotChgEl) {
      spotChgEl.textContent = '';
      spotChgEl.style.display = 'none';
    }

    // Immediately fetch & render index quotes ribbon and start 15s refresh loop
    this.loadIndexPrices();
    this._startIndexPricesPolling();

    const bodyEl = document.getElementById('standalone-options-flow-body');
    if (bodyEl) {
      bodyEl.innerHTML = `
        <div style="padding:48px 20px; text-align:center; color:#94a3b8; font-family:var(--font-mono, monospace);">
          <div style="font-size:32px; margin-bottom:12px; display:inline-block; animation:pulse 1.5s infinite;">🔥</div>
          <div style="font-size:16px; font-weight:800; color:#f8fafc;">Querying Schwab Option Chains for $${sym}...</div>
          <div style="font-size:12px; margin-top:6px; color:#64748b;">Loading session volumes, prior-session open interest &amp; the surfaced tape</div>
        </div>
      `;
    }

    try {
      let data = null;
      if (window.AppApi && typeof window.AppApi.getOptionsFlow === 'function') {
        data = await window.AppApi.getOptionsFlow(sym, forceRefresh);
      } else {
        const url = `/api/options-flow/${encodeURIComponent(sym)}${forceRefresh ? '?refresh=true' : ''}`;
        const res = await fetch(url);
        if (!res.ok) throw new Error(`HTTP ${res.status}: Failed to fetch options flow`);
        data = await res.json();
      }
      if (!data || data.status === 'error') {
        if (bodyEl) {
          bodyEl.innerHTML = `
            <div style="padding:32px; background:rgba(239,68,68,0.1); border:1px solid rgba(239,68,68,0.3); border-radius:10px; text-align:center; max-width:600px; margin:40px auto;">
              <div style="font-weight:800; color:#f87171; font-size:16px; margin-bottom:8px;">⚠️ Options Flow Notice</div>
              <p style="font-size:13px; color:#cbd5e1; margin-bottom:16px; line-height:1.5;">${data ? data.error : 'Could not retrieve option chain.'}</p>
              <button class="btn secondary" onclick="AppDesk.loadStandaloneOptionsFlow('${sym}', true)" style="font-weight:700;">🔄 Retry Schwab Query</button>
            </div>
          `;
        }
        return;
      }
      this._currentOptionsFlowData = data;
      this._drawDedicatedOptionsFlow(data, bodyEl);
    } catch (e) {
      if (bodyEl) {
        bodyEl.innerHTML = `<div style="padding:32px; color:#f87171; text-align:center;"><strong>Error:</strong> ${e.message}</div>`;
      }
    }
  },

  switchStandaloneTicker(ticker) {
    const sym = (ticker || 'SPY').toUpperCase().trim();
    if (window.history && window.history.pushState) {
      window.history.pushState(null, '', `/options-flow/${sym}`);
    }
    if (window.AppChat && typeof window.AppChat.setRevChatFocus === 'function') {
      window.AppChat.setRevChatFocus(sym);
    }
    this.loadStandaloneOptionsFlow(sym);
  },

  refreshStandaloneOptionsFlow() {
    this.loadStandaloneOptionsFlow(this._currentOptionsFlowTicker, true);
  },

  closeOptionsFlowModal() {
    const modal = document.getElementById('options-flow-modal');
    if (modal) modal.style.display = 'none';
    if (!document.getElementById('of-indexes-bar') && this._indexPricesTimer) {
      clearInterval(this._indexPricesTimer);
      this._indexPricesTimer = null;
    }
  },

  refreshOptionsFlowModal() {
    this.openOptionsFlowModal(this._currentOptionsFlowTicker, true);
  },

  setOptionsFlowFilter(filter) {
    this._optionsFlowFilter = filter;
    if (this._currentOptionsFlowData) {
      this._drawDedicatedOptionsFlow(this._currentOptionsFlowData);
    }
  },

  _indexPricesTimer: null,
  _lastIndexData: null,

  async loadIndexPrices(force = false) {
    try {
      let data = null;
      if (window.AppApi && typeof window.AppApi.getIndexQuotes === 'function') {
        data = await window.AppApi.getIndexQuotes(force);
      } else {
        const res = await fetch(`/api/indexes${force ? '?refresh=true' : ''}`);
        if (res.ok) data = await res.json();
      }
      if (data && data.indexes) {
        this._lastIndexData = data;
        this._renderIndexPills(data);
      }
    } catch (e) {
      console.warn("Failed to load index quotes:", e);
    }
  },

  _renderIndexPills(data) {
    if (!data || !data.indexes) return;
    const pillsContainer = document.getElementById('of-indexes-pills');
    const modalPillsContainer = document.getElementById('of-modal-indexes-strip');
    const timeEl = document.getElementById('of-indexes-time');
    if (timeEl && data.timestamp) {
      timeEl.textContent = `Updated ${data.timestamp}`;
    }

    const currentTicker = (this._currentOptionsFlowTicker || 'SPY').toUpperCase();
    const indexes = data.indexes || [];

    // If current ticker is in indexes, update header spot & change pill
    const currentIdx = indexes.find(i => i.symbol === currentTicker);
    const spotEl = document.getElementById('of-page-spot');
    const spotChgEl = document.getElementById('of-page-spot-chg');
    if (currentIdx && currentIdx.price) {
      if (spotEl) {
        spotEl.style.display = 'inline-block';
        spotEl.textContent = `$${Number(currentIdx.price).toFixed(2)}`;
      }
      if (spotChgEl) {
        spotChgEl.style.display = 'inline-block';
        const isUp = (currentIdx.change || 0) >= 0;
        const color = isUp ? 'var(--emerald, #059669)' : 'var(--rose, #dc2626)';
        const bg = isUp ? 'rgba(5,150,105,0.12)' : 'rgba(220,38,38,0.12)';
        spotChgEl.style.color = color;
        spotChgEl.style.background = bg;
        spotChgEl.style.border = `1px solid ${isUp ? 'rgba(5,150,105,0.25)' : 'rgba(220,38,38,0.25)'}`;
        spotChgEl.textContent = `${isUp ? '▲ +' : '▼ '}${Number(currentIdx.change_pct || 0).toFixed(2)}%`;
      }
    } else {
      // Current ticker is an individual stock or not in indexes list
      // Only clear spotChgEl if options flow data for this ticker does not provide change percentage
      if (spotChgEl && (!this._currentOptionsFlowData || this._currentOptionsFlowData.ticker !== currentTicker)) {
        spotChgEl.style.display = 'none';
        spotChgEl.textContent = '';
      }
    }

    if (pillsContainer) {
      pillsContainer.innerHTML = indexes.map(idx => {
        const isAct = idx.symbol === currentTicker;
        const isVix = idx.symbol === 'VIX';
        const pxStr = idx.price ? (isVix ? Number(idx.price).toFixed(2) : `$${Number(idx.price).toFixed(2)}`) : '--';
        const isUp = (idx.change || 0) >= 0;
        const chgPctVal = idx.change_pct != null ? Number(idx.change_pct) : null;
        const chgStr = chgPctVal != null ? `${isUp ? '+' : ''}${chgPctVal.toFixed(2)}%` : '';
        const chgColor = isVix
          ? (Number(idx.price) >= 25 ? 'var(--rose, #dc2626)' : (Number(idx.price) >= 20 ? 'var(--amber, #d97706)' : 'var(--emerald, #059669)'))
          : (isUp ? 'var(--emerald, #059669)' : 'var(--rose, #dc2626)');

        const clickHandler = isVix ? '' : `onclick="AppDesk.switchStandaloneTicker('${idx.symbol}')"`;
        const activeStyle = isAct
          ? 'border-color:var(--cyan); background:rgba(6,182,212,0.14); box-shadow:0 0 8px rgba(6,182,212,0.25);'
          : 'border-color:var(--border); background:var(--bg-subtle);';

        const safeName = String(idx.name || idx.symbol).replace(/"/g, '&quot;');

        return `
          <div ${clickHandler} class="of-index-pill ${isAct ? 'active' : ''}" style="cursor:${isVix ? 'default' : 'pointer'}; display:inline-flex; align-items:center; gap:6px; border:1px solid; ${activeStyle} border-radius:6px; padding:3px 9px; font-family:'JetBrains Mono',monospace; font-size:11px; transition:all 0.15s;" title="${safeName}${isVix ? '' : ' — Click to view Options Flow'}">
            <span style="font-weight:900; color:${isAct ? 'var(--cyan)' : 'var(--text-main)'};">${idx.symbol}</span>
            <span style="font-weight:800; color:var(--text-main);">${pxStr}</span>
            ${chgStr ? `<span style="font-size:10px; font-weight:800; color:${chgColor};">${isUp ? '▲' : '▼'} ${chgStr}</span>` : ''}
          </div>
        `;
      }).join('');
    }

    if (modalPillsContainer) {
      modalPillsContainer.innerHTML = indexes.filter(i => ['SPY', 'QQQ', 'IWM', 'SMH', 'SPX', 'DIA'].includes(i.symbol)).map(idx => {
        const isAct = idx.symbol === currentTicker;
        const pxStr = idx.price ? `$${Number(idx.price).toFixed(2)}` : '';
        return `
          <a href="/options-flow/${idx.symbol}" target="_blank" class="btn secondary ${isAct ? 'active' : ''}" style="font-size:10.5px; font-weight:800; padding:2px 7px; color:${isAct ? 'var(--cyan)' : 'var(--text-main)'}; text-decoration:none; display:inline-flex; align-items:center; gap:4px;" onclick="return AppDesk.handleOptionsFlowClick(event, '${idx.symbol}')" title="${idx.symbol} Flow (Ctrl/Cmd+Click for new tab)">
            <span>${idx.symbol}</span>
            ${pxStr ? `<span style="font-size:9.5px; opacity:0.85;">${pxStr}</span>` : ''}
          </a>
        `;
      }).join('');
    }
  },

  _startIndexPricesPolling() {
    if (this._indexPricesTimer) return;
    this._indexPricesTimer = setInterval(() => {
      const hasBar = document.getElementById('of-indexes-bar');
      const modal = document.getElementById('options-flow-modal');
      const isModalOpen = modal && getComputedStyle(modal).display !== 'none';
      if (hasBar || isModalOpen) {
        this.loadIndexPrices(false);
      } else {
        if (this._indexPricesTimer) {
          clearInterval(this._indexPricesTimer);
          this._indexPricesTimer = null;
        }
      }
    }, 15000);
  },

  _drawDedicatedOptionsFlow(data, targetContainer = null) {
    const bodyEl = targetContainer ||
                   document.getElementById('standalone-options-flow-body') ||
                   document.getElementById('options-flow-modal-body');
    if (!bodyEl || !data) return;

    const sym = data.ticker || this._currentOptionsFlowTicker || 'SPY';
    const spot = data.underlying_price ? `$${Number(data.underlying_price).toFixed(2)}` : '--';
    const zdLog = (data.verification && data.verification.zero_dte_card) || {};
    const zdN = zdLog.observations != null ? Number(zdLog.observations) : 0;
    const zdReq = zdLog.required || 200;

    const spotEl = document.getElementById('of-page-spot');
    const spotChgEl = document.getElementById('of-page-spot-chg');
    if (spotEl && data.underlying_price) {
      spotEl.style.display = 'inline-block';
      spotEl.textContent = spot;
    }
    const chgPctVal = data.net_percent_change != null ? data.net_percent_change : data.change_pct;
    if (spotChgEl) {
      if (chgPctVal != null && !isNaN(chgPctVal)) {
        spotChgEl.style.display = 'inline-block';
        const isUp = Number(chgPctVal) >= 0;
        const color = isUp ? 'var(--emerald, #059669)' : 'var(--rose, #dc2626)';
        const bg = isUp ? 'rgba(5,150,105,0.12)' : 'rgba(220,38,38,0.12)';
        spotChgEl.style.color = color;
        spotChgEl.style.background = bg;
        spotChgEl.style.border = `1px solid ${isUp ? 'rgba(5,150,105,0.25)' : 'rgba(220,38,38,0.25)'}`;
        spotChgEl.textContent = `${isUp ? '▲ +' : '▼ '}${Number(chgPctVal).toFixed(2)}%`;
      } else if (!data.indexes || !data.indexes.find(i => i.symbol === sym)) {
        spotChgEl.style.display = 'none';
        spotChgEl.textContent = '';
      }
    }
    if (data.indexes && Array.isArray(data.indexes)) {
      this._renderIndexPills({ indexes: data.indexes });
    }
    const totalAnomalies = data.total_anomalies_count || (data.anomalies || []).length;
    const callPremM = ((data.total_call_premium || 0) / 1e6).toFixed(1);
    const putPremM = ((data.total_put_premium || 0) / 1e6).toFixed(1);
    const callVol = (data.total_call_volume || 0).toLocaleString();
    const putVol = (data.total_put_volume || 0).toLocaleString();

    const sentStr = data.flow_sentiment || 'Neutral';
    const isBullish = sentStr === 'Bullish';
    const isBearish = sentStr === 'Bearish';
    const sentColor = isBullish ? '#10b981' : (isBearish ? '#f43f5e' : '#f59e0b');
    const sentLabel = data.sentiment_label || (isBearish ? 'Put-Heavy Chain' : (isBullish ? 'Call-Heavy Chain' : 'Two-Way Chain'));
    const putToCall = data.put_to_call != null ? Number(data.put_to_call).toFixed(2) : '--';
    const totalPremVal = (Number(data.total_call_premium || 0) + Number(data.total_put_premium || 0));
    const callPct = totalPremVal > 0 ? Math.round(((data.total_call_premium || 0) / totalPremVal) * 100) : 50;
    const putPct = 100 - callPct;

    const filter = this._optionsFlowFilter || 'ALL';
    const searchTxt = (this._optionsFlowSearchText || '').trim().toLowerCase();
    let allList = data.anomalies || [];
    let filteredList = allList;
    if (filter === 'CALL') filteredList = allList.filter(a => a.c_p === 'Call' || a.type === 'CALL');
    if (filter === 'PUT') filteredList = allList.filter(a => a.c_p === 'Put' || a.type === 'PUT');
    if (filter === 'SWEEP') filteredList = allList.filter(a => a.order_type === 'Sweep');
    if (filter === 'BLOCK') filteredList = allList.filter(a => a.order_type === 'Block' || a.order_type === 'Whale');
    if (filter === 'PURPLE') filteredList = allList.filter(a => a.is_unusual_purple);
    if (filter === 'WHALE') filteredList = allList.filter(a => a.is_whale_orange || (a.premium || 0) >= 1_000_000);

    if (searchTxt) {
      filteredList = filteredList.filter(a =>
        String(a.strike || '').includes(searchTxt) ||
        String(a.expiry || '').toLowerCase().includes(searchTxt) ||
        String(a.c_p || '').toLowerCase().includes(searchTxt) ||
        String(a.side || '').toLowerCase().includes(searchTxt) ||
        String(a.order_type || '').toLowerCase().includes(searchTxt)
      );
    }

    const callsCount = allList.filter(a => a.c_p === 'Call' || a.type === 'CALL').length;
    const putsCount = allList.filter(a => a.c_p === 'Put' || a.type === 'PUT').length;
    const sweepCount = allList.filter(a => a.order_type === 'Sweep').length;
    const blockCount = allList.filter(a => a.order_type === 'Block' || a.order_type === 'Whale').length;
    const purpleCount = allList.filter(a => a.is_unusual_purple).length;
    const whaleCount = allList.filter(a => a.is_whale_orange || (a.premium || 0) >= 1_000_000).length;

    // Build or extract 4-pillar AI Flow Intelligence
    let bullets = (data.ai_summary && data.ai_summary.bullets) ? data.ai_summary.bullets : [];
    if (!bullets.length) {
      const pcNum = Number(putToCall);
      const isPutHeavy = ((pcNum >= 1.20 && putPct >= 52) || (putPct >= 58 && pcNum >= 0.95)) && callPct < 58;
      const isCallHeavy = !isPutHeavy && (((pcNum <= 0.82 && callPct >= 52) || (callPct >= 58 && pcNum <= 1.05)) && putPct < 58);
      bullets.push({
        title: 'Flow Bias & Sentiment (Heuristic)',
        tag: (isPutHeavy ? 'PUT-HEAVY' : (isCallHeavy ? 'CALL-HEAVY' : 'BALANCED')) + ' · UNMEASURED',
        tone: isPutHeavy ? 'red' : (isCallHeavy ? 'green' : 'amber'),
        text: isPutHeavy
          ? `P/C ${putToCall} with ${putPct}% of session premium in puts ($${putPremM}M Puts vs $${callPremM}M Calls on ${putVol} vs ${callVol} contracts). Heuristic read — no measured edge.`
          : (isCallHeavy
            ? `P/C ${putToCall} with ${callPct}% of session premium in calls ($${callPremM}M Calls vs $${putPremM}M Puts on ${callVol} vs ${putVol} contracts). Heuristic read — no measured edge.`
            : `P/C ${putToCall}. Premium split: ${callPct}% Calls ($${callPremM}M) vs ${putPct}% Puts ($${putPremM}M). Heuristic read — no measured edge.`)
      });
      if (allList.length > 0) {
        const topAnoms = allList.slice(0, 3).map(a => {
          const voi = Number(a.open_interest || 0) > 0 ? `${a.vol_to_oi || 1}x vol/OI` : 'session volume (OI 0)';
          return `$${Number(a.strike).toFixed(0)} ${a.c_p || a.type} ($${((a.premium||0)/1e6).toFixed(1)}M session notional · ${voi} · last print ${a.side || 'Mid'})`;
        });
        bullets.push({
          title: 'Largest Session-Notional Contracts',
          tag: `${Math.min(4, allList.length)} LARGEST SESSION-NOTIONAL`,
          tone: 'orange',
          text: `Largest cumulative session notional (descriptive, unmeasured — not 'smart money'): ${topAnoms.join(', ')}.`
        });
      }
      bullets.push({
        title: 'Dealer GEX & Mechanics',
        tag: 'DESCRIPTIVE · DEALER SIGN ASSUMED',
        tone: 'purple',
        text: `Options open interest is prior-session. Dealer sign is assumed, not observed; wall strikes are reference levels, not support/resistance claims.`
      });
      bullets.push({
        title: 'Tape Context & Reference Levels',
        tag: 'DESCRIPTIVE CONTEXT — NOT A SIGNAL',
        tone: 'cyan',
        text: isPutHeavy
          ? `Put-heavy tape (unmeasured). Largest put session notional is a reference level, not a downside target.`
          : (isCallHeavy ? `Call-heavy tape (unmeasured). Largest call session notional is a reference level, not an upside target.` : `Two-way tape (unmeasured). No flow imbalance and no measured edge; walls are reference levels, not trade levels.`)
      });
    }

    const bulletIcons = {
      'Flow Bias & Sentiment (Heuristic)': '🎯',
      'Institutional Bias & Sentiment': '🎯',
      'Largest Session-Notional Contracts': '🐋',
      'Dominant Whale Clusters': '🐋',
      'Dealer GEX & Volatility Regime': '⚡',
      'Dealer GEX & Mechanics': '⚡',
      'Tape Context & Reference Levels': '♟️',
      'Tactical Intelligence & Key Levels': '♟️',
      'Tactical Playbook & Key Levels': '♟️'
    };

    const aiBulletsHtml = bullets.map(b => {
      const icon = bulletIcons[b.title] || '💡';
      let toneColor = '#38bdf8';
      let tagBg = 'rgba(56,189,248,0.12)';
      let tagBorder = 'rgba(56,189,248,0.25)';
      if (b.tone === 'red') {
        toneColor = '#f43f5e';
        tagBg = 'rgba(244,63,94,0.12)';
        tagBorder = 'rgba(244,63,94,0.25)';
      } else if (b.tone === 'green') {
        toneColor = '#10b981';
        tagBg = 'rgba(16,185,129,0.12)';
        tagBorder = 'rgba(16,185,129,0.25)';
      } else if (b.tone === 'orange') {
        toneColor = '#fb923c';
        tagBg = 'rgba(251,146,60,0.12)';
        tagBorder = 'rgba(251,146,60,0.25)';
      } else if (b.tone === 'purple') {
        toneColor = '#c084fc';
        tagBg = 'rgba(192,132,252,0.12)';
        tagBorder = 'rgba(192,132,252,0.25)';
      } else if (b.tone === 'amber') {
        toneColor = '#f59e0b';
        tagBg = 'rgba(245,158,11,0.12)';
        tagBorder = 'rgba(245,158,11,0.25)';
      }

      return `
        <div style="background:var(--bg-card); border:1px solid var(--border); border-radius:6px; padding:12px 14px; display:flex; flex-direction:column; gap:6px; box-shadow:var(--shadow-card);">
          <div style="display:flex; align-items:center; justify-content:space-between; gap:6px; flex-wrap:nowrap;">
            <div style="display:flex; align-items:center; gap:6px;">
              <span style="font-size:14px;">${icon}</span>
              <span style="font-size:11px; font-weight:800; color:var(--text-main); text-transform:uppercase; letter-spacing:0.4px;">${b.title}</span>
            </div>
            <span style="font-size:9.5px; font-weight:900; padding:2px 7px; border-radius:4px; color:${toneColor}; background:${tagBg}; border:1px solid ${tagBorder}; white-space:nowrap;">${b.tag}</span>
          </div>
          <div style="font-size:12px; color:var(--text-muted); line-height:1.5; font-weight:500;">
            ${b.text}
          </div>
        </div>
      `;
    }).join('');

    const rows = filteredList.map(a => {
      const isCall = a.c_p === 'Call' || a.type === 'CALL';
      const isPurple = a.is_unusual_purple;
      const isWhale = a.is_whale_orange || (a.premium || 0) >= 1_000_000;

      let rowStyle = 'border-bottom:1px solid var(--border); transition:background 0.15s;';
      if (isWhale) {
        rowStyle += 'background:rgba(249,115,22,0.1); border-left:3px solid #f97316;';
      } else if (isPurple) {
        rowStyle += 'background:rgba(124,58,237,0.1); border-left:3px solid #a855f7;';
      }

      const pVal = a.premium || 0;
      const premStr = pVal >= 1e6
        ? `$${(pVal / 1e6).toFixed(2)}M`
        : `$${(pVal / 1000).toFixed(1)}k`;

      const orderType = String(a.order_type || 'Split');
      const typeBadge = orderType === 'Whale'
        ? '<span class="pill orange" style="font-size:9px; padding:2px 6px; font-weight:900;" title="Cumulative session notional >= $1M, not a single block">≥$1M</span>'
        : (orderType === 'Sweep'
          ? '<span class="pill amber" style="font-size:9px; padding:2px 6px; font-weight:800;">SWEEP</span>'
          : (orderType === 'Block'
            ? '<span class="pill cyan" style="font-size:9px; padding:2px 6px; font-weight:800;">BLOCK</span>'
            : '<span class="pill" style="font-size:9px; padding:2px 6px; font-weight:800; color:var(--text-muted); background:var(--bg-subtle); border:1px solid var(--border);">SPLIT</span>'));

      const bsBadge = a.b_s === 'BUY'
        ? '<span style="color:#10b981; font-weight:900; font-family:\'JetBrains Mono\',monospace; font-size:11px;">BUY</span>'
        : (a.b_s === 'SELL'
          ? '<span style="color:#f43f5e; font-weight:900; font-family:\'JetBrains Mono\',monospace; font-size:11px;">SELL</span>'
          : '<span style="color:var(--text-dim); font-weight:900; font-family:\'JetBrains Mono\',monospace; font-size:11px;">MID</span>');

      const sideColor = a.side === 'Ask' || a.side === 'Above' ? '#10b981' : (a.side === 'Bid' || a.side === 'Below' ? '#f43f5e' : 'var(--text-muted)');
      const voiStr = Number(a.open_interest || 0) > 0 ? `${a.vol_to_oi || 0}x` : 'OI 0';

      return `
        <tr style="${rowStyle}">
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-size:11px; color:var(--text-muted); white-space:nowrap;">${a.time || '--'}</td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-size:11.5px; font-weight:700; color:var(--text-main); white-space:nowrap;">${a.expiry} <span style="font-size:9.5px; color:var(--text-dim);">(${a.dte || 0}d)</span></td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-weight:900; font-size:13px; color:var(--text-main);">${Number(a.strike).toFixed(1)}</td>
          <td style="padding:7px 8px; font-weight:900; font-size:11.5px; color:${isCall ? '#10b981' : '#f43f5e'};">${isCall ? 'CALL' : 'PUT'}</td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-size:11.5px; color:var(--text-muted);">${a.spot ? '$' + Number(a.spot).toFixed(2) : spot}</td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-size:11px; font-weight:700; color:${sideColor};">${a.side || 'Mid'}</td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-weight:700; font-size:12px; color:var(--text-main);">$${Number(a.price || 0).toFixed(2)}</td>
          <td style="padding:7px 8px;">${bsBadge}</td>
          <td style="padding:7px 8px;">${typeBadge}</td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-weight:800; font-size:12px; color:var(--text-main);">${Number(a.volume || 0).toLocaleString()}</td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-size:11.5px; color:var(--text-muted);">${Number(a.open_interest || 0).toLocaleString()}</td>
          <td style="padding:7px 10px; font-family:'JetBrains Mono',monospace; font-weight:800; font-size:11.5px;">
            ${isPurple ? `<span style="color:#c084fc; font-weight:900;">🟣 ${voiStr}</span>` : `<span style="color:var(--text-dim);">${voiStr}</span>`}
          </td>
          <td style="padding:7px 12px; font-family:'JetBrains Mono',monospace; font-weight:900; font-size:13px; color:${isCall ? '#10b981' : '#f43f5e'}; text-align:right;">
            ${premStr}
          </td>
        </tr>
      `;
    }).join('');

    let zSetup = data.zero_dte_setup || (data.ai_summary && data.ai_summary.zero_dte_setup);
    if (!zSetup && allList.length > 0) {
      const near0d = allList.filter(a => Number(a.dte || 0) === 0);
      const candidatesList = near0d.length > 0 ? near0d : allList.filter(a => Number(a.dte || 0) <= 1);
      const isNextDte = near0d.length === 0 && candidatesList.length > 0;
      const expLabel = isNextDte ? '1DTE' : '0DTE';

      const numSpot = Number(data.underlying_price || 0);
      const pcVal = Number(putToCall);
      const isBear = ((pcVal >= 1.20 && putPct >= 52) || (putPct >= 58 && pcVal >= 0.95)) && callPct < 58;
      const isBull = !isBear && (((pcVal <= 0.82 && callPct >= 52) || (callPct >= 58 && pcVal <= 1.05)) && putPct < 58);
      const targetSide = isBear ? 'Put' : (isBull ? 'Call' : null);

      if (targetSide && numSpot > 0) {
        const sideCandidates = candidatesList.filter(a => (a.c_p || a.type) === targetSide && Math.abs(Number(a.strike || 0) - numSpot) / numSpot <= 0.035);
        sideCandidates.sort((a, b) => {
          const aAsk = (a.side === 'Ask' || a.side === 'Above') ? 2 : 1;
          const bAsk = (b.side === 'Ask' || b.side === 'Above') ? 2 : 1;
          return ((b.premium || 0) * bAsk * Math.sqrt(b.vol_to_oi || 1)) - ((a.premium || 0) * aAsk * Math.sqrt(a.vol_to_oi || 1));
        });
        const best = sideCandidates[0];
        const chosenStrike = best ? Number(best.strike) : Math.round(numSpot);
        const bestPremM = best ? ((best.premium || 0) / 1e6).toFixed(1) : '0.0';
        const bestSide = best ? (best.side || 'Mid') : 'ATM';
        const bestVoi = best ? (best.vol_to_oi || 1) : 1;
        const bestOi = best ? Number(best.open_interest || 0) : 0;
        const bestVoiTxt = bestOi > 0 ? `${bestVoi}x session volume/OI` : 'session volume (OI 0)';

        if (isBear) {
          zSetup = {
            verdict: 'TAKE_PUTS',
            verdict_label: 'PUT FLOW BIAS (CONTEXT)',
            conviction: 4,
            measured: false,
            play: `${sym} ${expLabel} $${chosenStrike.toFixed(0)}P reference`,
            side: 'PUT',
            expiry: expLabel,
            strike: chosenStrike,
            entry: `$${numSpot.toFixed(2)} (reference spot)`,
            stop: `$${(numSpot + Math.max(1.5, numSpot * 0.004)).toFixed(2)} (5m close invalidation)`,
            target1: `$${(numSpot - Math.max(2.5, numSpot * 0.006)).toFixed(2)} (reference extension)`,
            time_box: 'Flat before 3:45 PM ET EOD',
          why: `Descriptive put flow (${putToCall} P/C, ${putPct}% Puts; context only): $${bestPremM}M cumulative session notional at the $${chosenStrike.toFixed(0)} strike (last print ${bestSide}; ${bestVoiTxt}). Reference only — not a trade signal.`,
            kill_it_if: 'Spot 5m candle closes back above the reference spot on volume. This invalidates the tape read; it is not a trade stop.'
          };
        } else {
          zSetup = {
            verdict: 'TAKE_CALLS',
            verdict_label: 'CALL FLOW BIAS (CONTEXT)',
            conviction: 4,
            measured: false,
            play: `${sym} ${expLabel} $${chosenStrike.toFixed(0)}C reference`,
            side: 'CALL',
            expiry: expLabel,
            strike: chosenStrike,
            entry: `$${numSpot.toFixed(2)} (reference spot)`,
            stop: `$${(numSpot - Math.max(1.5, numSpot * 0.004)).toFixed(2)} (5m close invalidation)`,
            target1: `$${(numSpot + Math.max(2.5, numSpot * 0.006)).toFixed(2)} (reference extension)`,
            time_box: 'Flat before 3:45 PM ET EOD',
            why: `Descriptive call flow (${putToCall} P/C, ${callPct}% Calls; context only): $${bestPremM}M cumulative session notional at the $${chosenStrike.toFixed(0)} strike (last print ${bestSide}; ${bestVoiTxt}). Reference only — not a trade signal.`,
            kill_it_if: 'Spot 5m candle closes back below the reference spot on volume. This invalidates the tape read; it is not a trade stop.'
          };
        }
      } else {
        zSetup = {
          verdict: 'STAND_ASIDE',
          verdict_label: 'STAND ASIDE (BALANCED)',
          conviction: 3,
          measured: false,
          play: `${sym} ${expLabel} — NO FLOW IMBALANCE`,
          side: 'NEUTRAL',
          expiry: expLabel,
          strike: Math.round(numSpot),
          entry: '--',
          stop: '--',
          target1: '--',
          time_box: 'Wait for confirmed price level cross',
          why: `Balanced options tape (P/C ${putToCall}, ${putPct}% Puts / ${callPct}% Calls). Descriptive context only.`,
          kill_it_if: 'Trade only from validated price levels.'
        };
      }
    }

    const escFlow = (v) => String(v == null ? '' : v).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    let zeroDteHtml = '';
    if (zSetup && zSetup.verdict_label) {
      // Fail closed: only an explicit measured=true may render as a trade ticket.
      const isContext = zSetup.measured !== true;
      const isPut = !isContext && zSetup.verdict === 'TAKE_PUTS';
      const isCall = !isContext && zSetup.verdict === 'TAKE_CALLS';
      const isCondor = !isContext && zSetup.verdict === 'TAKE_CONDOR';
      const isDark = Boolean(document.documentElement && document.documentElement.getAttribute && document.documentElement.getAttribute('data-theme') === 'dark');
      const cardBg = isDark
        ? (isPut
            ? 'linear-gradient(135deg, rgba(244,63,94,0.14) 0%, rgba(15,23,42,0.95) 100%)'
            : (isCall
                ? 'linear-gradient(135deg, rgba(16,185,129,0.14) 0%, rgba(15,23,42,0.95) 100%)'
                : (isCondor
                    ? 'linear-gradient(135deg, rgba(6,182,212,0.16) 0%, rgba(15,23,42,0.95) 100%)'
                    : 'linear-gradient(135deg, rgba(245,158,11,0.1) 0%, rgba(15,23,42,0.95) 100%)')))
        : (isPut
            ? 'linear-gradient(135deg, rgba(254,242,242,0.95) 0%, rgba(255,255,255,0.95) 100%)'
            : (isCall
                ? 'linear-gradient(135deg, rgba(240,253,244,0.95) 0%, rgba(255,255,255,0.95) 100%)'
                : (isCondor
                    ? 'linear-gradient(135deg, rgba(236,254,255,0.95) 0%, rgba(255,255,255,0.95) 100%)'
                    : 'linear-gradient(135deg, rgba(254,252,232,0.95) 0%, rgba(255,255,255,0.95) 100%)')));
      const cardBorder = isPut ? 'rgba(244,63,94,0.4)' : (isCall ? 'rgba(16,185,129,0.4)' : (isCondor ? 'rgba(6,182,212,0.45)' : 'rgba(245,158,11,0.3)'));
      const badgeColor = isPut ? '#dc2626' : (isCall ? '#059669' : (isCondor ? '#0891b2' : '#d97706'));
      const badgeBg = isPut ? 'rgba(244,63,94,0.12)' : (isCall ? 'rgba(16,185,129,0.12)' : (isCondor ? 'rgba(6,182,212,0.14)' : 'rgba(245,158,11,0.12)'));
      const playColor = isDark
        ? (isPut ? '#fda4af' : (isCall ? '#86efac' : (isCondor ? '#67e8f9' : '#fde68a')))
        : (isPut ? '#b91c1c' : (isCall ? '#047857' : (isCondor ? '#0e7490' : '#b45309')));

      zeroDteHtml = `
        <!-- 0DTE flow context (gems/revanth-0dte): unmeasured cards are reference levels, never a ticket -->
        <div style="background:${cardBg}; border:1px solid ${cardBorder}; border-radius:10px; padding:16px 20px; box-shadow:var(--shadow-card);">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:12px; border-bottom:1px solid var(--border); padding-bottom:10px;">
            <div style="display:flex; align-items:center; gap:10px;">
              <span style="font-size:24px;">⚡</span>
              <div>
                <div style="font-size:10px; font-weight:900; letter-spacing:0.8px; color:var(--text-muted); text-transform:uppercase;">${isContext ? '0DTE FLOW CONTEXT · REVANTH-0DTE GEM' : '0DTE TACTICAL ACTION PLAY · REVANTH-0DTE GEM'}</div>
                <div style="display:flex; align-items:center; gap:10px; margin-top:3px; flex-wrap:wrap;">
                  <span style="font-family:'JetBrains Mono',monospace; font-size:17px; font-weight:900; color:${playColor};">${escFlow(zSetup.play || '')}</span>
                  <span style="font-size:11px; font-weight:900; padding:2px 9px; border-radius:5px; color:${badgeColor}; background:${badgeBg}; border:1px solid ${badgeColor};">${escFlow(zSetup.verdict_label || '')}</span>
                  ${isContext ? '<span style="font-size:10px; font-weight:900; padding:2px 8px; border-radius:5px; color:#b45309; background:rgba(245,158,11,0.14); border:1px solid rgba(245,158,11,0.45);">NOT A TRADE · CONTEXT ONLY</span>' : ''}
                </div>
              </div>
            </div>
            <div style="display:flex; align-items:center; gap:14px; font-family:'JetBrains Mono',monospace; font-size:11.5px; flex-wrap:wrap;">
              ${isContext
                ? `<span style="color:#d97706; font-weight:800;">Forward-logged · ${zdN}/${zdReq} · not yet measured</span>`
                : `<span>Conviction: <b style="color:var(--text-main); font-size:13px;">${zSetup.conviction || 7}/10</b></span>`}
              <span style="color:var(--border);">|</span>
              <span style="color:#f59e0b; font-weight:700;">⏱️ ${escFlow(zSetup.time_box || 'Flat by 3:45 PM ET EOD')}</span>
              <span style="color:var(--border);">|</span>
              <span style="color:var(--text-dim);">as of ${escFlow(data.as_of || data.cached_at || '—')} ET</span>
            </div>
          </div>

          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:10px; background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:10px 14px; margin-bottom:12px; font-family:'JetBrains Mono',monospace;">
            <div>
              <div style="color:var(--text-muted); font-size:9.5px; font-weight:700; text-transform:uppercase;">${isContext ? 'REFERENCE SPOT' : 'ENTRY ZONE'}</div>
              <div style="font-weight:900; color:var(--text-main); font-size:13px; margin-top:2px;">${escFlow(zSetup.entry || '--')}</div>
            </div>
            <div>
              <div style="color:var(--text-muted); font-size:9.5px; font-weight:700; text-transform:uppercase;">${isContext ? 'INVALIDATION REF' : 'STOP LOSS'}</div>
              <div style="font-weight:900; color:#dc2626; font-size:13px; margin-top:2px;">${escFlow(zSetup.stop || '--')}</div>
            </div>
            <div>
              <div style="color:var(--text-muted); font-size:9.5px; font-weight:700; text-transform:uppercase;">${isContext ? 'GAMMA WALL REF' : 'TARGET 1'}</div>
              <div style="font-weight:900; color:#059669; font-size:13px; margin-top:2px;">${escFlow(zSetup.target1 || '--')}</div>
            </div>
            <div>
              <div style="color:var(--text-muted); font-size:9.5px; font-weight:700; text-transform:uppercase;">EXPIRY WINDOW</div>
              <div style="font-weight:900; color:var(--cyan); font-size:13px; margin-top:2px;">${escFlow(zSetup.expiry || '0DTE')}</div>
            </div>
          </div>

          <div style="display:flex; flex-direction:column; gap:6px; font-size:12px; line-height:1.5;">
            <div><b style="color:var(--cyan); font-size:11.5px;">WHY (Card &amp; Tape):</b> <span style="color:var(--text-muted);">${escFlow(zSetup.why || '')}</span></div>
            <div><b style="color:#dc2626; font-size:11.5px;">${isContext ? 'INVALIDATION IF' : 'KILL IT IF'}:</b> <span style="color:var(--text-muted);">${escFlow(zSetup.kill_it_if || '')}</span></div>
          </div>
        </div>
      `;
    }

    const dc = data.direction_compass;
    const compassHtml = (dc && Array.isArray(dc.factors) && dc.factors.length) ? (() => {
      const v = String(dc.verdict || 'MIXED');
      const vCol = v === 'UP' ? '#10b981' : (v === 'DOWN' ? '#f43f5e' : (v.includes('PINNED') ? '#06b6d4' : '#f59e0b'));
      const fChips = dc.factors.map(f => {
        const fc = f.dir === 'UP' ? '#10b981' : (f.dir === 'DOWN' ? '#f43f5e' : (f.dir === 'PINNED' ? '#06b6d4' : '#f59e0b'));
        return `<div style="flex:1; min-width:170px; background:var(--bg-subtle); border:1px solid var(--border); border-left:3px solid ${fc}; border-radius:6px; padding:7px 10px;">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; font-size:9.5px; font-weight:800; color:var(--text-muted); text-transform:uppercase;">
            <span>${escFlow(f.name)}</span>
            <span style="color:${fc}; font-family:'JetBrains Mono',monospace;">${escFlow(f.dir)}</span>
          </div>
          <div style="font-size:11px; color:var(--text-main); font-weight:600; margin-top:3px; font-family:'JetBrains Mono',monospace;">${escFlow(f.detail)}</div>
        </div>`;
      }).join('');
      return `
        <div class="card" style="padding:14px 18px; background:var(--bg-card); border:1px solid ${vCol}; box-shadow:var(--shadow-card); margin-bottom:12px;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
            <div style="display:flex; align-items:center; gap:10px;">
              <span style="font-size:10px; font-weight:900; letter-spacing:0.8px; color:var(--text-muted); text-transform:uppercase;">🧭 5-FACTOR INDEX DIRECTION COMPASS</span>
              <span style="font-size:13px; font-weight:900; padding:2px 10px; border-radius:5px; color:${vCol}; border:1px solid ${vCol}; font-family:'JetBrains Mono',monospace;">${escFlow(v)} (${dc.score >= 0 ? '+' : ''}${dc.score})</span>
              <span style="font-size:9.5px; font-weight:800; padding:2px 7px; border-radius:4px; color:#b45309; background:rgba(245,158,11,0.12); border:1px solid rgba(245,158,11,0.35);">DESCRIPTIVE · UNMEASURED</span>
            </div>
            <span style="font-size:10.5px; color:var(--text-muted);">Price Structure · 25Δ IV Skew · VIX/SMH Lead · 0DTE GEX · Kalshi Odds</span>
          </div>
          <div style="display:flex; flex-wrap:wrap; gap:8px;">${fChips}</div>
        </div>`;
    })() : '';

    const ver = data.verification || {};
    const gexVal = (ver.gex_walls && ver.gex_walls.validation) || {};
    const gexLong = gexVal.LONG_GAMMA || {};
    const verChip = (label) => `<span class="pill amber" style="font-size:9.5px; font-weight:800; padding:2px 8px;">${escFlow(label)}</span>`;
    const verificationHtml = `
      <div class="card" style="padding:10px 16px; border:1px solid var(--border); box-shadow:var(--shadow-card); background:var(--bg-card);">
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; font-size:10px; color:var(--text-muted);">
          <span style="font-weight:900; letter-spacing:0.7px; text-transform:uppercase;">VERIFICATION &amp; PROVENANCE</span>
          ${verChip(`FLOW BIAS: ${(ver.flow_bias && ver.flow_bias.badge) || 'CONTEXT'}`)}
          ${verChip(`GEX WALLS: ${(ver.gex_walls && ver.gex_walls.badge) || 'CONTEXT'} · next-day containment ${gexLong.wall_containment_pct != null ? gexLong.wall_containment_pct + '%' : '—'} (n=${gexLong.n != null ? gexLong.n : '—'})`)}
          ${verChip(`0DTE CARD: ${(ver.zero_dte_card && ver.zero_dte_card.badge) || 'UNMEASURED'}`)}
          <span style="font-family:'JetBrains Mono',monospace;">Source: ${escFlow(ver.source || 'Schwab option chain')} · as of ${escFlow(ver.as_of_et || data.as_of || '—')} ET · ${escFlow(ver.chain_days || data.days_out || '—')}-day chain · scorecard ${escFlow(ver.scorecard_scored_at || '—')}</span>
        </div>
        <div style="font-size:10px; color:var(--text-dim); margin-top:4px; line-height:1.5;">
          ${escFlow(ver.oi_note || 'Open interest is prior-session; volume and premium are cumulative session totals')} · ${escFlow(ver.side_note || "Side is the last print's location vs the current quote, not the direction of the session's volume")} · Flow bias, GEX walls and the 0DTE card are descriptive/unmeasured, not trade signals.
        </div>
      </div>`;

    bodyEl.innerHTML = `
      ${compassHtml}
      ${verificationHtml}
      <!-- Top Analytics Banner (Cumulative Chain Positioning) -->
      <div class="card" style="padding:14px 18px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:16px; background:var(--bg-card); border:1px solid var(--border); box-shadow:var(--shadow-card);">
        <!-- Sentiment & True Description -->
        <div style="display:flex; flex-direction:column; gap:4px; min-width:200px;">
          <div style="font-size:10px; font-weight:800; letter-spacing:0.8px; color:var(--text-muted); text-transform:uppercase;">SURFACED TAPE POSITIONING</div>
          <div style="display:flex; align-items:center; gap:8px;">
            <span style="font-size:18px; font-weight:900; color:${sentColor};">${sentStr.toUpperCase()}</span>
            <span style="font-size:12px; color:var(--text-main); font-weight:600;">· ${sentLabel}</span>
          </div>
          <div style="font-size:9.5px; color:var(--text-dim);">P/C + premium-share heuristic · unmeasured · not a signal</div>
        </div>

        <!-- Put to Call Ratio -->
        <div style="display:flex; flex-direction:column; gap:4px; min-width:140px;">
          <div style="font-size:10px; font-weight:800; letter-spacing:0.8px; color:var(--text-muted); text-transform:uppercase;">PUT / CALL TAPE VOLUME RATIO</div>
          <div style="display:flex; align-items:center; gap:8px;">
            <span style="font-size:20px; font-weight:900; font-family:'JetBrains Mono',monospace; color:${isBearish ? '#dc2626' : (isBullish ? '#059669' : 'var(--text-main)')};">${putToCall}</span>
            <span style="font-size:11px; color:var(--text-muted);">${isBearish ? '🔴 Heavy Puts' : (isBullish ? '🟢 Heavy Calls' : 'Balanced')}</span>
          </div>
        </div>

        <!-- Traded Premium Distribution & Visual Bar -->
        <div style="display:flex; flex-direction:column; gap:4px; min-width:240px; flex:1;">
          <div style="display:flex; justify-content:space-between; font-size:10px; font-weight:800; letter-spacing:0.8px; color:var(--text-muted); text-transform:uppercase;">
            <span>SESSION NOTIONAL (LAST PRICE)</span>
            <span style="font-family:'JetBrains Mono',monospace; color:var(--text-main);">$${((Number(data.total_call_premium || 0) + Number(data.total_put_premium || 0))/1e6).toFixed(1)}M Total</span>
          </div>
          <div style="display:flex; align-items:center; justify-content:space-between; font-size:11.5px; font-family:'JetBrains Mono',monospace; font-weight:800;">
            <span style="color:#059669;">Calls: ${callPct}% ($${callPremM}M)</span>
            <span style="color:#dc2626;">Puts: ${putPct}% ($${putPremM}M)</span>
          </div>
          <div style="width:100%; height:6px; background:var(--border); border-radius:3px; overflow:hidden; display:flex;">
            <div style="width:${callPct}%; height:100%; background:#10b981; transition:width 0.3s;" title="Calls: ${callPct}% ($${callPremM}M)"></div>
            <div style="width:${putPct}%; height:100%; background:#f43f5e; transition:width 0.3s;" title="Puts: ${putPct}% ($${putPremM}M)"></div>
          </div>
        </div>

        <!-- Legend Pills -->
        <div style="display:flex; align-items:center; gap:8px;">
          <span class="pill purple" style="font-size:10px; font-weight:800; padding:3px 8px;">🟣 Vol &gt; OI (session)</span>
          <span class="pill orange" style="font-size:10px; font-weight:800; padding:3px 8px;">🟠 $1M+ Session Notional</span>
        </div>
      </div>

      ${zeroDteHtml}

      <!-- AI Flow Intelligence & Whale Digest (Unusual Whales Model) -->
      <div class="card" style="padding:14px 18px; border:1px solid var(--border); box-shadow:var(--shadow-card); background:var(--bg-card);">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; border-bottom:1px solid var(--border); padding-bottom:8px;">
          <div style="display:flex; align-items:center; gap:8px;">
            <span style="font-size:18px;">🧠</span>
            <div>
              <span style="font-size:13px; font-weight:900; letter-spacing:0.6px; color:var(--cyan);">FLOW INTELLIGENCE &amp; WHALE DIGEST</span>
              <span style="font-size:10px; color:var(--text-muted); margin-left:8px;">DETERMINISTIC TAPE READ · DESCRIPTIVE ONLY</span>
            </div>
          </div>
          <span class="pill cyan" style="font-size:9.5px; font-weight:800; padding:2px 8px;">DETERMINISTIC</span>
        </div>

        <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap:10px;">
          ${aiBulletsHtml}
        </div>
      </div>

      <!-- Filter Chips Strip & Search -->
      <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          <button class="btn secondary ${filter === 'ALL' ? 'active' : ''}" onclick="AppDesk.setOptionsFlowFilter('ALL')" style="padding:4px 10px; font-size:11px; font-weight:800; border-radius:6px;">
            SURFACED (${allList.length})
          </button>
          <button class="btn secondary ${filter === 'CALL' ? 'active' : ''}" onclick="AppDesk.setOptionsFlowFilter('CALL')" style="padding:4px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#10b981;">
            CALLS (${callsCount})
          </button>
          <button class="btn secondary ${filter === 'PUT' ? 'active' : ''}" onclick="AppDesk.setOptionsFlowFilter('PUT')" style="padding:4px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#f43f5e;">
            PUTS (${putsCount})
          </button>
          <button class="btn secondary ${filter === 'SWEEP' ? 'active' : ''}" onclick="AppDesk.setOptionsFlowFilter('SWEEP')" style="padding:4px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#f59e0b;">
            ⚡ SWEEPS (${sweepCount})
          </button>
          <button class="btn secondary ${filter === 'BLOCK' ? 'active' : ''}" onclick="AppDesk.setOptionsFlowFilter('BLOCK')" style="padding:4px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#06b6d4;">
            🧱 BLOCKS + ≥$1M (${blockCount})
          </button>
          <button class="btn secondary ${filter === 'PURPLE' ? 'active' : ''}" onclick="AppDesk.setOptionsFlowFilter('PURPLE')" style="padding:4px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#c084fc;">
            🟣 VOL &gt; OI (${purpleCount})
          </button>
          <button class="btn secondary ${filter === 'WHALE' ? 'active' : ''}" onclick="AppDesk.setOptionsFlowFilter('WHALE')" style="padding:4px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#fb923c;">
            🟠 $1M+ NOTIONAL (${whaleCount})
          </button>
        </div>
        <div style="display:flex; align-items:center; gap:8px;">
          <input id="of-tape-search-input" type="text" placeholder="Filter strike/expiry..." value="${this._optionsFlowSearchText || ''}" oninput="AppDesk.setOptionsFlowSearch(this.value)" style="padding:3px 8px; font-size:11px; background:var(--bg-input); border:1px solid var(--border); border-radius:5px; color:var(--text-main); width:150px; font-family:'JetBrains Mono',monospace;" />
          <div style="font-size:11px; font-family:'JetBrains Mono',monospace; color:var(--text-muted); white-space:nowrap;">
            Spot: <b style="color:var(--text-main);">${spot}</b> · as of ${data.as_of || data.cached_at || '—'} ET
          </div>
        </div>
      </div>

      <!-- Live Tape Table -->
      <div style="background:var(--bg-card); border:1px solid var(--border); border-radius:8px; overflow-x:auto; overflow-y:auto; max-height:580px; overscroll-behavior:auto; box-shadow:var(--shadow-card);">
        <table style="width:100%; border-collapse:collapse; font-size:12px; text-align:left;">
          <thead style="position:sticky; top:0; background:var(--bg-subtle); border-bottom:1px solid var(--border); z-index:2;">
            <tr style="color:var(--text-muted); font-size:10.5px; font-weight:800; letter-spacing:0.6px; text-transform:uppercase;">
              <th style="padding:8px 10px;">LAST TRADE</th>
              <th style="padding:8px 10px;">EXPIRY</th>
              <th style="padding:8px 10px;">STRIKE</th>
              <th style="padding:8px 8px;">C/P</th>
              <th style="padding:8px 10px;">CHAIN SPOT</th>
              <th style="padding:8px 10px;">SIDE</th>
              <th style="padding:8px 10px;">PRICE</th>
              <th style="padding:8px 8px;">B/S</th>
              <th style="padding:8px 8px;">TYPE</th>
              <th style="padding:8px 10px;">VOLUME</th>
              <th style="padding:8px 10px;">PRIOR OI</th>
              <th style="padding:8px 10px;">VOL / PRIOR OI</th>
              <th style="padding:8px 12px; text-align:right;">SESSION NOTIONAL</th>
            </tr>
          </thead>
          <tbody>
            ${rows || '<tr><td colspan="13" style="text-align:center; padding:36px; color:var(--text-muted); font-size:13px; font-weight:600;">No records matching this filter.</td></tr>'}
          </tbody>
        </table>
      </div>

      <div style="font-size:10px; color:var(--text-dim); line-height:1.6; padding:2px 4px 8px;">
        <b>Provenance:</b> Schwab option chain (60s cache) · GEX 0-1 DTE (120s cache) · as of ${data.as_of || data.cached_at || '—'} ET · Open interest is prior-session · Volume and notional are cumulative session totals valued at the last price, not tick-by-tick premium · ${escFlow(ver.tape_note || 'Totals and P/C cover the surfaced tape (dust under 50 contracts and $25k excluded), not the entire chain')} · Side is the last print's location vs the current quote, not the direction of the session's volume · Flow bias, GEX walls and the 0DTE card are descriptive/unmeasured, not trade signals.
      </div>
    `;
  },

  getRegimeMetadata(regimeCode, flowObj = null) {
    const TONES = {
      red: { tone: 'var(--rose-light)', bg: 'rgba(244,63,94,0.08)', border: 'rgba(244,63,94,0.3)' },
      green: { tone: 'var(--emerald)', bg: 'rgba(5,150,105,0.08)', border: 'rgba(5,150,105,0.3)' },
      cyan: { tone: 'var(--cyan)', bg: 'rgba(6,182,212,0.08)', border: 'rgba(6,182,212,0.3)' },
      amber: { tone: 'var(--amber)', bg: 'rgba(245,158,11,0.08)', border: 'rgba(245,158,11,0.3)' },
      blue: { tone: 'var(--cyan-light)', bg: 'rgba(6,182,212,0.08)', border: 'rgba(6,182,212,0.3)' },
      muted: { tone: 'var(--text-muted)', bg: 'var(--bg-subtle)', border: 'var(--border)' },
    };
    const DEFAULTS = {
      EXPANSION_BEARISH: ['Downside Volatility Expansion', 'Downside Expansion (-GEX)', '🔴', 'red', 90, 'UNFAVORABLE'],
      EXPANSION_BULLISH: ['Bullish Trend Support', 'Bullish Trend (+GEX)', '🟢', 'green', 35, 'SELECTIVE'],
      ACCELERATION_BULLISH: ['Upside Volatility Squeeze', 'Upside Squeeze (-GEX)', '🚀', 'cyan', 85, 'UNFAVORABLE'],
      DEFENSIVE_PULLBACK: ['Defensive Flip / Skew Watch', 'Defensive Watch', '🛡️', 'amber', 55, 'HIGH_RISK'],
      BREADTH_DIVERGENCE: ['Divergent Breadth Watch', 'Breadth Divergence', '⚠️', 'amber', 70, 'HIGH_RISK'],
      PINNED_RANGE: ['Range-Bound / Mean-Reverting', 'Pinned Range (+GEX)', '🎯', 'blue', 20, 'FAVORED'],
    };
    const c = (flowObj && flowObj.regime_config) || {};
    const d = DEFAULTS[regimeCode];
    const clean = (regimeCode || 'UNKNOWN').replace(/_/g, ' ');
    const palette = TONES[c.tone || (d && d[3]) || 'muted'] || TONES.muted;
    return {
      name: c.display_name || (d ? d[0] : clean.replace(/\b\w/g, l => l.toUpperCase())),
      short: c.short_title || c.display_name || (d ? d[1] : clean),
      icon: c.icon || (d ? d[2] : '🌊'),
      badge: c.gamma_label || c.gamma_status || 'Unclassified (Unmeasured)',
      tone: palette.tone,
      bg: palette.bg,
      border: palette.border,
      volatility_score: c.volatility_score != null ? c.volatility_score : (d ? d[4] : 50),
      volatility_label: c.volatility_label || 'Descriptive Only (Unmeasured)',
      condor_verdict: c.condor_verdict || (d ? d[5] : 'NEUTRAL'),
      condor_badge: c.condor_badge || 'DESCRIPTIVE CONTEXT',
      prohibited: c.prohibited_strategies || [],
      prohibited_why: c.prohibited_reason || 'Dealer gamma sign is assumed, not observed; never a trade gate.',
      favored: c.favored_strategies || ['Evaluate ticker-specific merit'],
      tactical_rule: c.tactical_rule || 'Trade strictly from setup-specific Data Window levels.',
    };
  },

  formatRegimeLabel(flowData, short = false, withIcon = true) {
    if (!flowData) return 'MACRO FLOW';
    if (typeof flowData === 'string') {
      const meta = this.getRegimeMetadata(flowData, null);
      const label = short ? meta.short : meta.name;
      return withIcon ? `${meta.icon} ${label}` : label;
    }
    const hasIntra = flowData.intraday_regime && flowData.intraday_regime !== 'UNKNOWN';
    const etfVals = flowData.etfs ? Object.values(flowData.etfs) : [];
    const sessList = etfVals.map(r => r && r.index_setup && r.index_setup.session).filter(Boolean);
    const isAnyRth = sessList.length ? sessList.includes('RTH') : (flowData.is_rth !== undefined ? Boolean(flowData.is_rth) : true);
    const code = hasIntra ? flowData.intraday_regime : (flowData.master_regime || 'UNKNOWN');
    const cfgWrap = hasIntra ? { regime_config: flowData.intraday_regime_config || {} } : flowData;
    const meta = this.getRegimeMetadata(code, cfgWrap);
    const label = short ? (hasIntra ? `${isAnyRth ? '0DTE' : '1DTE'} ${meta.short}` : meta.short) : meta.name;
    return withIcon ? `${meta.icon} ${label}` : label;
  },

  renderEtfFlowBar(flowData) {
    if (this._todaySubTab === 'flow') return '';
    const data = flowData || this._etfFlowData || (this._lastTodayData && this._lastTodayData.etf_flow);
    if (!data || !data.etfs) {
      return `
        <div class="station-card" style="padding:14px 18px; margin-bottom:12px; border-left:4px solid var(--cyan-glow); background:linear-gradient(90deg, rgba(6,182,212,0.06) 0%, var(--bg-surface) 60%);">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">
            <div style="display:flex; align-items:center; gap:10px;">
              <span style="font-size:20px;">🌊</span>
              <div>
                <span style="font-size:13.5px; font-weight:900; letter-spacing:0.7px; color:var(--text-main);">BIG 4 MACRO FLOW &amp; DEALER GAMMA (GEX)</span>
                <div style="font-size:11px; color:var(--text-muted); margin-top:2px;">SPY, QQQ, IWM, SMH dealer gamma walls, flip inflection &amp; options order flow.</div>
              </div>
            </div>
            <button id="btn-fetch-etf-flow" class="btn btn-fetch-etf-flow" style="font-size:11px; padding:6px 16px; font-weight:800;" onclick="AppDesk.fetchEtfFlowNow(true)">
              🔄 Fetch Live Flow &amp; GEX Now
            </button>
          </div>
        </div>
      `;
    }
    return `<div style="margin-bottom:14px;">${this.renderEtfFlowTab(data)}</div>`;
  },

  renderIndexSetupBlock(idx, compact) {
    if (!idx || !idx.symbol) return '';
    const esc = (v) => String(v == null ? '' : v).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    const f2 = (v) => (v != null && isFinite(Number(v))) ? `$${Number(v).toFixed(2)}` : '–';
    const gate = idx.timing_gate || {};
    const ip = idx.intraday_plan || {};
    const cp = idx.condor_plan || {};
    const sp = idx.swing_plan || {};
    const scp = idx.swing_condor || {};
    const em = idx.em || {};
    const fmtPct = (v) => (v != null && isFinite(Number(v))) ? `${Number(v).toFixed(1)}%` : 'n/a';

    let emUsed = null;
    if (em.priced && em.dollar > 0 && idx.day_open > 0 && idx.spot > 0) {
      emUsed = Math.min(999, (Math.abs(idx.spot - idx.day_open) / em.dollar) * 100).toFixed(0) + '%';
    }

    const stateTone = (st, side) => {
      if (st === 'TRIGGERED') return side === 'SHORT' ? 'var(--rose-light)' : (side === 'CONDOR' ? 'var(--cyan)' : 'var(--green)');
      if (st === 'ARMED' || st === 'NEXT_SESSION') return 'var(--cyan)';
      if (st === 'EXHAUSTED_EM') return 'var(--amber)';
      return 'var(--text-dim)';
    };
    const statePill = (st, side, tag) => st ? `
      <span class="pill" style="font-size:9px; font-weight:800; border:1px solid ${stateTone(st, side)}; color:${stateTone(st, side)}; padding:1px 6px;">
        ${tag || (st === 'NEXT_SESSION' ? 'NEXT SESSION' : st)}${side ? ` ${side}` : ''}
      </span>` : '';
    // Live empirical badge from the backend measurement registry (never a hardcoded UNMEASURED):
    // payload carries {status, badge, n, win_rate, mean_r}; falls back to measured flag only.
    const measPill = (measured, m) => {
      const st = (m && m.status) || (measured ? 'MEASURED' : 'FORWARD_LOG');
      const txt = (m && m.badge) || (measured ? 'MEASURED' : 'FWD LOG');
      const col = st === 'MEASURED' ? 'var(--green)'
        : (st === 'MEASURED_NEGATIVE' ? 'var(--rose-light)'
          : (st === 'CONTEXT' ? 'var(--text-dim)' : 'var(--amber)'));
      return `
      <span class="pill" style="font-size:8.5px; font-weight:900; padding:1px 5px; border:1px solid ${col}; color:${col};" title="${esc((m && (m.source || '')) || 'measurement registry')}">
        ${esc(txt)}
      </span>`;
    };
    const optLine = (opt) => {
      if (!opt || !opt.priced) return opt && opt.why ? `<div style="font-size:9.5px; color:var(--text-dim); margin-top:2px;">options: ${esc(opt.why)}</div>` : '';
      const g = opt.greeks;
      const gParts = g ? [
        g.delta != null ? `Δ ${g.delta}` : null,
        g.theta_usd != null ? `Θ $${Number(g.theta_usd).toFixed(0)}/d` : null,
        g.vega_usd != null ? `ν $${Number(g.vega_usd).toFixed(0)}/1%IV` : null,
      ].filter(Boolean) : [];
      const gTxt = gParts.length ? ` · ${gParts.join(' · ')}` : '';
      if (opt.structure === 'IRON_CONDOR') {
        const cLegs = opt.legs_label || `${opt.put_long_strike}/${opt.put_short_strike}P · ${opt.call_short_strike}/${opt.call_long_strike}C`;
        const cr = opt.mid_credit != null ? `credit $${Number(opt.mid_credit).toFixed(2)}` : '';
        const mp = opt.max_profit != null ? `max +$${Number(opt.max_profit).toFixed(0)}` : '';
        const ml = opt.max_loss != null ? `max -$${Number(opt.max_loss).toFixed(0)}` : '';
        const be = (opt.lower_breakeven != null && opt.upper_breakeven != null)
          ? `BE $${Number(opt.lower_breakeven).toFixed(2)}–$${Number(opt.upper_breakeven).toFixed(2)}` : '';
        return `<div style="font-size:10px; color:#67e8f9; font-family:var(--font-mono); margin-top:2px;" title="IRON_CONDOR ${esc(opt.expiration)}">
          IRON_CONDOR ${opt.expiration || ''} ${esc(cLegs)} ${opt.dte != null ? `(${opt.dte}DTE)` : ''} · ${[cr, mp, ml, be].filter(Boolean).join(' · ')}${gTxt}
        </div>`;
      }
      const legs = opt.long_strike != null
        ? `${opt.long_strike}/${opt.short_strike}`
        : `${opt.strike}`;
      const cost = opt.cost_usd != null ? `max loss $${Number(opt.cost_usd).toFixed(0)}` : (opt.mid != null ? `mid $${Number(opt.mid).toFixed(2)}` : '');
      return `<div style="font-size:10px; color:#c084fc; font-family:var(--font-mono); margin-top:2px;" title="${esc(opt.structure)} ${esc(opt.expiration)}">
        ${opt.structure} ${opt.expiration || ''} ${legs} ${opt.dte != null ? `(${opt.dte}DTE)` : ''} · ${cost}${opt.r_at_t1 != null ? ` · R@T1 ${opt.r_at_t1}` : ''}${gTxt}
      </div>`;
    };

    // Compact card face: surface live 0DTE Condor when triggered alongside directional state.
    if (compact) {
      const branches = Array.isArray(ip.branches) ? ip.branches : [];
      const spotPx = Number(idx.spot || 0);
      const sortedBranches = branches.slice().sort((a, b) => {
        if (spotPx > 0) {
          const da = Math.abs(Number(a.entry || 0) - spotPx);
          const db = Math.abs(Number(b.entry || 0) - spotPx);
          if (Math.abs(da - db) > 0.01) return da - db;
        }
        return (Number(b.rr) || 0) - (Number(a.rr) || 0);
      });
      const best = sortedBranches[0];
      const condorLive = cp && cp.state === 'TRIGGERED' && cp.option && cp.option.priced;
      const rthEntry = ip.entry ?? ip.retest_entry ?? ip.armed_entry;
      const rthSide = ip.side || ip.armed_side;
      const tone = condorLive && ip.state !== 'TRIGGERED' ? 'var(--cyan)' : stateTone(ip.state, rthSide);
      const head = condorLive && ip.state !== 'TRIGGERED'
        ? `${cp.horizon || '0DTE'} CONDOR`
        : (ip.state === 'NEXT_SESSION' ? 'NEXT SESSION' : (ip.state || 'WAIT'));
      const branchTxt = b => `<span style="font-family:var(--font-mono); font-size:10.5px; color:${b.side === 'SHORT' ? 'var(--rose-light)' : 'var(--green)'}; font-weight:800;">
               ${b.side === 'SHORT' ? '▼' : '▲'} ${esc(b.label)} ${f2(b.entry)} → ${f2(b.target_1)} · ${b.rr}R
             </span>`;
      const showMultiNext = !(condorLive && ip.state !== 'TRIGGERED') && ip.state === 'NEXT_SESSION' && sortedBranches.length > 1;
      const bestTxt = condorLive && ip.state !== 'TRIGGERED'
        ? `<span style="font-family:var(--font-mono); font-size:10.5px; color:var(--cyan); font-weight:800;">
             ${esc(cp.option.legs_label)} · cr $${Number(cp.option.mid_credit).toFixed(2)} (+$${Number(cp.option.max_profit).toFixed(0)}/-$${Number(cp.option.max_loss).toFixed(0)})
           </span>`
        : (showMultiNext
          ? sortedBranches.slice(0, 3).map(branchTxt).join('')
          : (best
            ? branchTxt(best)
            : (rthEntry != null && ip.target_1 != null
              ? `<span style="font-family:var(--font-mono); font-size:10.5px; color:${rthSide === 'SHORT' ? 'var(--rose-light)' : 'var(--green)'}; font-weight:800;">
                   ${rthSide === 'SHORT' ? '▼' : '▲'} ${f2(rthEntry)} → ${f2(ip.target_1)}${ip.rr != null ? ` · ${ip.rr}R` : ''}
                 </span>`
              : `<span style="font-size:10px; color:var(--text-muted);">${esc((ip.why || 'no plan').slice(0, 64))}</span>`)));
      const activeCount = Array.isArray(idx.active_trades) ? idx.active_trades.length : 0;
      const shownCount = showMultiNext ? Math.min(sortedBranches.length, 3) : ((condorLive || best || rthEntry != null) ? 1 : 0);
      const extraTrades = Math.max(0, activeCount - shownCount);
      const extraBranches = Math.max(0, sortedBranches.length - Math.max(shownCount, 1));
      return `
        <div onclick="AppDesk.openIndexPlanModal('${esc(idx.symbol)}')" title="Click for all 0DTE &amp; Swing trades"
             style="cursor:pointer; background:var(--bg-surface); border:1px solid ${condorLive ? 'rgba(6,182,212,0.45)' : 'var(--border-subtle)'}; border-radius:8px; padding:8px 10px; display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          <span style="font-size:9px; font-weight:900; letter-spacing:0.5px; color:var(--text-dim);">INDEX PLAN</span>
          <span class="pill" style="font-size:9px; font-weight:800; border:1px solid ${tone}; color:${tone}; padding:1px 6px;">${head}${!condorLive && rthSide ? ` ${rthSide}` : ''}</span>
          ${bestTxt}
          ${extraTrades > 0 ? `<span style="font-size:9px; color:var(--cyan); font-weight:800;">+${extraTrades} trade${extraTrades > 1 ? 's' : ''}</span>` : (extraBranches > 0 ? `<span style="font-size:9px; color:var(--text-dim);">+${extraBranches}</span>` : '')}
          <span style="margin-left:auto; font-size:10px; color:var(--cyan); font-weight:800;">details →</span>
        </div>`;
    }

    const gateTone = gate.allowed ? 'var(--green)' : 'var(--amber)';
    const levels = `VWAP ${f2(idx.vwap)} · OR ${f2(idx.or_low)}–${f2(idx.or_high)} · PDL/PDH ${f2(idx.pdl)}/${f2(idx.pdh)}`;
    const biasTone = { EXPANSION_UP: 'var(--green)', EXPANSION_DOWN: 'var(--rose-light)', PINNED: 'var(--cyan)', NEUTRAL: 'var(--text-dim)' }[ip.gex_bias] || 'var(--text-dim)';
    const biasLabel = { EXPANSION_UP: '-GEX TAILWIND ↑', EXPANSION_DOWN: '-GEX TAILWIND ↓', PINNED: '+GEX PINNED', NEUTRAL: 'GEX NEUTRAL' }[ip.gex_bias];
    const vc = idx.vol_context || {};
    const fdte = vc.front_dte != null ? `${vc.front_dte}DTE` : '0DTE';
    const stats = `SMA200 ${f2(sp.sma200)} · RSI(2) ${sp.rsi2 != null ? sp.rsi2 : 'n/a'} · IVR ${fmtPct(idx.iv_rank)}`
      + (vc.atm_iv_30d != null ? ` · IV30 ${Number(vc.atm_iv_30d).toFixed(1)}%` : '')
      + (vc.hv30 != null ? ` · HV30 ${Number(vc.hv30).toFixed(1)}%` : '')
      + (vc.iv_hv_spread != null ? ` · IV-HV ${Number(vc.iv_hv_spread) >= 0 ? '+' : ''}${Number(vc.iv_hv_spread).toFixed(1)}pt` : '')
      + (vc.skew_25d_0dte != null ? ` · ${fdte} skew ${Number(vc.skew_25d_0dte) >= 0 ? '+' : ''}${Number(vc.skew_25d_0dte).toFixed(1)}pt` : '')
      + (vc.vix != null ? ` · VIX ${Number(vc.vix).toFixed(2)}` : '')
      + (em.priced ? ` · EM ±$${Number(em.dollar).toFixed(2)}${emUsed ? ` (used ${emUsed})` : ''}` : '')
      + (ip.flip_dist_pct != null ? ` · flip ${Number(ip.flip_dist_pct) > 0 ? '+' : ''}${Number(ip.flip_dist_pct).toFixed(1)}%` : '');

    const branchesHtml = (ip.setup_type === 'NEXT_SESSION' && Array.isArray(ip.branches) && ip.branches.length)
      ? ip.branches.map(b => `
          <div style="font-size:10px; font-family:var(--font-mono); margin-top:3px; color:${b.side === 'SHORT' ? 'var(--rose-light)' : 'var(--green)'};" title="${esc(b.why)}">
            <b>${esc(b.label)}</b> · E ${f2(b.entry)} · S ${f2(b.stop)} · T1 ${f2(b.target_1)}${b.target_basis === '1.5ATR' ? ' (1.5ATR)' : ''} · ${b.rr}R
          </div>`).join('')
      : '';

    const rejectedHtml = (ip.setup_type === 'NEXT_SESSION' && Array.isArray(ip.rejected) && ip.rejected.length)
      ? ip.rejected.slice(0, 2).map(r => `
          <div style="font-size:9.5px; font-family:var(--font-mono); margin-top:2px; color:var(--text-dim);" title="${esc(r.reason)}">
            ✕ ${esc(r.label)} ${f2(r.entry)} → ${f2(r.target_1)} · ${r.rr}R — ${esc(r.reason)}
          </div>`).join('')
      : '';

    const openMenu = ip.zero_dte_menu || {};
    const openMenuHtml = (openMenu.call && openMenu.call.priced) || (openMenu.put && openMenu.put.priced)
      ? `<div style="font-size:10px; font-family:var(--font-mono); color:var(--cyan); margin-top:2px;">
          0DTE Open Quotes:
          ${openMenu.call && openMenu.call.priced ? `<span style="color:var(--green);">CALL ${openMenu.call.strike}C @ $${Number(openMenu.call.mid).toFixed(2)} ($${Number(openMenu.call.cost_usd).toFixed(0)})</span>` : ''}
          ${(openMenu.call && openMenu.call.priced && openMenu.put && openMenu.put.priced) ? ' · ' : ''}
          ${openMenu.put && openMenu.put.priced ? `<span style="color:var(--rose-light);">PUT ${openMenu.put.strike}P @ $${Number(openMenu.put.mid).toFixed(2)} ($${Number(openMenu.put.cost_usd).toFixed(0)})</span>` : ''}
        </div>`
      : '';

    const ipLevelsHtml = ip.state === 'TRIGGERED'
      ? `<div style="font-size:11px; font-family:var(--font-mono); font-weight:800; color:var(--text-main); margin-top:3px;">
          E ${f2(ip.entry)} · S ${f2(ip.stop)} · T1 ${f2(ip.target_1)} · R:R ${ip.rr ?? '–'}${ip.rvol != null ? ` · RVOL ${ip.rvol}x` : ''}
        </div>${optLine(ip.option)}`
      : (ip.retest_entry != null
        ? `<div style="font-size:10.5px; font-family:var(--font-mono); font-weight:800; color:var(--cyan); margin-top:3px;">
            Retest ${f2(ip.retest_entry)} · S ${f2(ip.stop)} · T1 ${f2(ip.target_1)}${ip.rr != null ? ` · R:R ${ip.rr}` : ''}
          </div>${optLine(ip.option)}`
        : (ip.armed_entry != null && ip.stop != null
          ? `<div style="font-size:10.5px; font-family:var(--font-mono); font-weight:700; color:var(--text-main); margin-top:3px;">
              ${ip.setup_type === 'OPENING_DRIVE' ? 'Open Drive' : 'Armed'} ${esc(ip.armed_side || '')} ${f2(ip.armed_entry)} · S ${f2(ip.stop)} · T1 ${f2(ip.target_1)}${ip.rr != null ? ` · R:R ${ip.rr}` : ''}
            </div>${optLine(ip.option)}${openMenuHtml}`
          : openMenuHtml));

    const ipLine = ip.state ? `
      <div style="margin-top:6px;">
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          <span style="font-size:9px; font-weight:900; color:var(--text-dim);">INTRADAY (0-2DTE)</span>
          ${statePill(ip.state, ip.side || ip.armed_side)}${measPill(ip.measured, ip.measurement)}
          ${biasLabel ? `<span class="pill" style="font-size:8.5px; font-weight:800; border:1px solid ${biasTone}; color:${biasTone}; padding:1px 5px;" title="Descriptive dealer-gamma context (unmeasured) — not a signal on its own">${biasLabel}</span>` : ''}
        </div>
        ${ipLevelsHtml}${branchesHtml}${rejectedHtml}
        <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">${esc(ip.why)}</div>
      </div>` : '';

    const cpLine = cp.state ? `
      <div style="margin-top:6px; border-top:1px dashed var(--border-subtle); padding-top:6px;">
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          <span style="font-size:9px; font-weight:900; color:var(--cyan);">${esc(cp.horizon || '0DTE')} IRON CONDOR</span>
          ${statePill(cp.state, 'CONDOR')}${measPill(cp.measured, cp.measurement)}
          ${cp.contracts != null ? `<span class="pill" style="font-size:8.5px; font-weight:800; border:1px solid var(--border); color:var(--text-main); padding:1px 5px;">${cp.contracts} ct${cp.contracts === 1 ? '' : 's'}${cp.risk_usd != null ? ` · risk $${Number(cp.risk_usd).toFixed(0)}` : ''}</span>` : ''}
        </div>
        ${(cp.floor_anchor != null && cp.ceiling_anchor != null) ? `<div style="font-size:10px; font-family:var(--font-mono); color:var(--text-main); margin-top:3px;">
          Wings anchored outside ${f2(cp.floor_anchor)} – ${f2(cp.ceiling_anchor)}${cp.stop ? ` · Stop ${esc(cp.stop)}` : ''} · ${esc(cp.time_box || '50% credit or 15:30 ET')}
        </div>` : ''}
        ${optLine(cp.option)}
        <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">${esc(cp.why)}</div>
      </div>` : '';

    const spLine = sp.state ? `
      <div style="margin-top:6px; border-top:1px dashed var(--border-subtle); padding-top:6px;">
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          <span style="font-size:9px; font-weight:900; color:var(--text-dim);">SWING (14-45DTE)</span>
          ${statePill(sp.state, sp.side)}${sp.state === 'TRIGGERED' ? measPill(sp.measured, sp.measurement) : ''}
        </div>
        ${sp.state === 'TRIGGERED' ? `
        <div style="font-size:11px; font-family:var(--font-mono); font-weight:800; color:var(--text-main); margin-top:3px;">
          ${sp.rule ? sp.rule.replace('INDEX_', '').replace(/_/g, ' ') : ''} · E ${f2(sp.entry)} · S ${f2(sp.stop)} · T1 ${f2(sp.target_1)} · R:R ${sp.rr ?? '–'}
        </div>${optLine(sp.option)}` : ''}
        <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">${esc(sp.why)}</div>
      </div>` : '';

    const scpLine = (scp && (scp.state === 'TRIGGERED' || scp.state === 'ARMED')) ? `
      <div style="margin-top:6px; border-top:1px dashed var(--border-subtle); padding-top:6px;">
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          <span style="font-size:9px; font-weight:900; color:#c084fc;">SWING CONDOR (14-45DTE)</span>
          ${statePill(scp.state, 'CONDOR')}${measPill(scp.measured, scp.measurement)}
          ${scp.contracts != null ? `<span class="pill" style="font-size:8.5px; font-weight:800; border:1px solid var(--border); color:var(--text-main); padding:1px 5px;">${scp.contracts} ct${scp.contracts === 1 ? '' : 's'}${scp.risk_usd != null ? ` · risk $${Number(scp.risk_usd).toFixed(0)}` : ''}</span>` : ''}
        </div>
        ${optLine(scp.option)}
        <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">${esc(scp.why)}</div>
      </div>` : '';

    // Priced, validated multi-leg candidates (vertical / broken-wing butterfly) from the live chain. Per-contract $.
    const oc = Array.isArray(idx.option_candidates) ? idx.option_candidates : [];
    const per = (v) => (v != null && isFinite(Number(v))) ? `$${(Number(v) * 100).toFixed(0)}` : '∞';
    const legTxt = (l) => `${l.qty > 0 ? '+' : '−'}${Math.abs(l.qty)}×${esc(l.strike)}${esc(l.side)}`;
    const candLines = oc.length ? `
        <div style="margin-top:6px; padding-top:6px; border-top:1px dashed var(--border);">
          <div style="font-size:9px; font-weight:900; letter-spacing:0.5px; color:var(--text-dim);">OPTION STRUCTURES · ${esc(oc[0].expiry || '')} · natural fills · descriptive, unmeasured</div>
          ${oc.map((c) => {
            const m = c.measurement || {};
            const tone = m.status === 'MEASURED' ? 'var(--green)' : (m.status === 'MEASURED_NEGATIVE' ? 'var(--rose-light)' : 'var(--text-dim)');
            const rr = c.reward_risk != null ? `${Number(c.reward_risk).toFixed(2)}R` : 'n/a';
            return `<div style="font-size:10px; font-family:var(--font-mono); margin-top:3px;" title="Held to expiry, no commissions. Ranked by reward/risk only; not a signal.">
              <b style="color:var(--cyan);">${esc(String(c.structure || '').replace(/_/g, ' '))}</b>
              <span style="color:var(--text-main);">${(c.legs || []).map(legTxt).join(' ')}</span><br>
              <span style="color:var(--text-muted);">${esc(c.kind)} ${per(Math.abs(c.net_debit))} · max +${per(c.max_profit)} / −${per(c.max_loss)} · R:R ${rr} · BE ${(c.breakevens || []).map(esc).join(' / ') || '–'}</span>
              <span style="color:${tone}; font-weight:800;">${esc(m.status || 'UNMEASURED')} n=${Number(m.n || 0)}</span>
            </div>`;
          }).join('')}
        </div>` : '';

    return `
      <div style="background:var(--bg-surface); border:1px solid var(--border-subtle); border-radius:8px; padding:10px 12px; font-size:11px;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; gap:6px;">
          <span style="font-size:9px; font-weight:900; letter-spacing:0.5px; color:var(--text-dim);">INDEX STRUCTURE &amp; TRADE PLAN</span>
          <span class="pill" style="font-size:8.5px; font-weight:800; border:1px solid ${gateTone}; color:${gateTone}; padding:1px 6px;" title="${esc(gate.why)}">
            ${gate.label || gate.code || 'SESSION'}
          </span>
        </div>
        <div style="font-size:10px; font-family:var(--font-mono); color:var(--text-main); font-weight:700;">${levels}</div>
        <div style="font-size:9.5px; font-family:var(--font-mono); color:var(--text-muted); margin-top:2px;">${stats}</div>
        ${ipLine}${cpLine}${spLine}${scpLine}${candLines}
      </div>`;
  },

  openIndexPlanModal(sym) {
    const flow = this._etfFlowData || (this._lastTodayData && this._lastTodayData.etf_flow) || null;
    const rec = flow && ((flow.etfs && flow.etfs[sym]) || (flow.index_gex && flow.index_gex[sym])) || null;
    const idx = rec ? rec.index_setup : null;
    this._indexPlanSym = sym;
    let modal = document.getElementById('index-plan-modal');
    if (!modal) {
      modal = document.createElement('div');
      modal.id = 'index-plan-modal';
      modal.style.cssText = 'position:fixed; inset:0; background:rgba(0,0,0,0.7); display:none; align-items:center; justify-content:center; z-index:9999; padding:24px;';
      // Minimize only when the press AND release land on the backdrop — a drag that
      // starts inside the modal (text selection, scrollbar) must not dock it.
      modal.onmousedown = (e) => { modal._pressOnOverlay = (e.target === modal); };
      modal.onclick = (e) => {
        const ok = modal._pressOnOverlay && e.target === modal;
        modal._pressOnOverlay = false;
        if (ok) AppDesk.minimizeIndexPlanModal();
      };
      document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && modal.style.display !== 'none') AppDesk.minimizeIndexPlanModal();
      });
      document.body.appendChild(modal);
    }
    const openDock = document.getElementById('index-plan-dock');
    if (openDock) openDock.style.display = 'none';
    const esc = (v) => String(v == null ? '' : v).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    const gate = (idx && idx.timing_gate) || {};
    const toneMap = { purple: '#c084fc', cyan: 'var(--cyan)', amber: 'var(--amber)', green: 'var(--green)', rose: 'var(--rose-light)', muted: 'var(--text-dim)' };
    const plainBullets = (idx && Array.isArray(idx.plain_summary)) ? idx.plain_summary : [];
    const plainHtml = plainBullets.length ? `
      <div style="background:linear-gradient(180deg, rgba(6,182,212,0.08), rgba(6,182,212,0.025)); border:1px solid rgba(6,182,212,0.38); border-radius:10px; padding:13px 15px; margin-bottom:14px; box-shadow:0 4px 18px rgba(0,0,0,0.25);">
        <div style="display:flex; align-items:center; gap:8px; margin-bottom:8px;">
          <span style="font-size:11.5px; font-weight:900; letter-spacing:0.6px; color:var(--cyan);">💬 IN PLAIN ENGLISH</span>
          <span class="pill" style="font-size:9px; font-weight:800; border:1px solid var(--border-subtle); color:var(--text-dim); padding:1px 6px;">from the numbers · no AI</span>
        </div>
        ${plainBullets.map(b => {
          const tone = toneMap[b.tone] || 'var(--text-dim)';
          return `<div style="font-size:12.5px; line-height:1.55; color:var(--text-main); margin-top:7px;">
            <b style="color:${tone};">${esc(b.title)}:</b> ${esc(b.text)}
          </div>`;
        }).join('')}
        <div style="font-size:9.5px; line-height:1.45; color:var(--text-dim); border-top:1px solid var(--border-subtle); margin-top:10px; padding-top:8px;">
          <b>Decoder:</b> VWAP = today's average price · OR = first 15-minute range · PDL/PDH = yesterday's low/high · SMA200 = long-term trend line · RSI(2) = short-term stretch<br>
          IVR = option expensiveness · IV30/HV30 = 30-day implied vs realized vol · IV-HV = vol spread · 25Δ skew = put vs call IV · VIX = market vol gauge · EM = expected move · R:R = reward compared with risk · GEX = options positioning · DTE = days to expiration · FWD LOG = not enough historical proof yet
        </div>
      </div>` : '';
    const bullets = (idx && Array.isArray(idx.ai_summary)) ? idx.ai_summary : [];
    const summaryHtml = bullets.length ? `
      <div style="background:var(--bg-surface); border:1px solid rgba(124,58,237,0.35); border-radius:10px; padding:12px 14px; margin-bottom:14px; box-shadow:0 4px 18px rgba(0,0,0,0.25);">
        <div style="display:flex; align-items:center; gap:8px; margin-bottom:8px;">
          <span style="font-size:11px; font-weight:900; letter-spacing:0.6px; color:#c084fc;">🧠 TECHNICAL PLAN READ</span>
          <span class="pill" style="font-size:9px; font-weight:800; border:1px solid var(--border-subtle); color:var(--text-dim); padding:1px 6px;">deterministic · no model</span>
        </div>
        ${bullets.map(b => {
          const tone = toneMap[b.tone] || 'var(--text-dim)';
          return `<div style="display:flex; gap:8px; margin-top:6px; align-items:flex-start;">
            <span class="pill" style="flex:0 0 auto; font-size:8.5px; font-weight:900; border:1px solid ${tone}; color:${tone}; padding:1px 6px; margin-top:1px;">${esc(b.tag || '')}</span>
            <div style="font-size:11.5px; line-height:1.5; color:var(--text-main);">
              <b style="color:${tone};">${esc(b.title)}:</b> ${esc(b.text)}
            </div>
          </div>`;
        }).join('')}
      </div>` : '';

    modal.innerHTML = `
      <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:14px; width:min(820px, 96vw); max-height:min(86vh, 760px); display:flex; flex-direction:column; overflow:hidden; box-shadow:0 20px 60px rgba(0,0,0,0.5);">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; padding:14px 18px; border-bottom:1px solid var(--border); flex:0 0 auto;">
          <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
            <span style="font-size:17px; font-weight:900; color:var(--cyan); font-family:var(--font-mono);">${esc(sym)}</span>
            <span style="font-size:12px; font-weight:800; color:var(--text-main);">Index Structure &amp; Trade Plan</span>
            <span class="pill" style="font-size:9.5px; font-weight:800; border:1px solid ${gate.allowed ? 'var(--green)' : 'var(--amber)'}; color:${gate.allowed ? 'var(--green)' : 'var(--amber)'}; padding:1px 7px;">${esc(gate.label || gate.code || 'SESSION')}</span>
            ${(() => {
              const st = (idx && idx.measurement && idx.measurement.status) || (idx && idx.measured ? 'MEASURED' : 'FORWARD_LOG');
              const mCol = st === 'MEASURED' ? 'var(--green)'
                : (st === 'MEASURED_NEGATIVE' ? 'var(--rose-light)'
                  : (st === 'CONTEXT' ? 'var(--text-dim)' : 'var(--amber)'));
              const mTxt = (idx && idx.measurement && idx.measurement.badge) || (idx && idx.measured ? 'MEASURED' : 'FWD LOG · n<200');
              return `<span class="pill" style="font-size:9px; font-weight:800; border:1px solid ${mCol}; color:${mCol}; padding:1px 6px;" title="Empirical replay verdict — MEASURED lanes passed every era/half gate; FWD LOG lanes are still accumulating observations">${esc(mTxt)}</span>`;
            })()}
          </div>
          <div style="display:flex; gap:6px; flex:0 0 auto; flex-wrap:wrap;">
            ${idx ? `<button class="btn secondary" onclick="AppDesk.discussIndexPlan('${esc(sym)}','discuss')" style="padding:3px 10px; font-size:11px; font-weight:800; color:var(--blue);" title="Open Rev Chat with this plan read attached">💬 Discuss</button>` : ''}
            <button class="btn secondary" onclick="AppDesk.checkPreTrade('${esc(sym)}','CONDOR')" style="padding:3px 10px; font-size:11px; font-weight:800; color:#67e8f9;">✓ Check condor</button>
            <button class="btn secondary" onclick="AppDesk.checkPreTrade('${esc(sym)}','LONG')" style="padding:3px 10px; font-size:11px; font-weight:800; color:var(--cyan);">✓ Check buy</button>
            <button class="btn secondary" onclick="AppDesk.checkPreTrade('${esc(sym)}','SHORT')" style="padding:3px 10px; font-size:11px; font-weight:800; color:var(--rose-light);">✓ Check short</button>
            <button class="btn secondary" onclick="AppDesk.minimizeIndexPlanModal()" style="padding:3px 9px; font-size:12px; font-weight:800;" title="Minimize to bottom-right dock">🗕</button>
            <button class="btn secondary" onclick="AppDesk.closeIndexPlanModal(event)" style="padding:3px 12px; font-size:12px; font-weight:800;">✕ Close</button>
          </div>
        </div>
        <div id="index-pretrade-result" style="flex:0 0 auto;"></div>
        <div style="padding:14px 18px; overflow-y:auto; flex:1 1 auto; min-height:0;">
          ${plainHtml}
          ${summaryHtml}
          ${idx ? `<div style="display:flex; gap:6px; flex-wrap:wrap; margin:-6px 0 12px;">
            <button class="btn secondary" onclick="AppDesk.discussIndexPlan('${esc(sym)}','plain')" style="padding:3px 10px; font-size:10.5px; font-weight:700; color:var(--green);">🗣️ Explain simply</button>
            <button class="btn secondary" onclick="AppDesk.discussIndexPlan('${esc(sym)}','option')" style="padding:3px 10px; font-size:10.5px; font-weight:700; color:var(--violet);">🎯 Price / critique the option</button>
            <button class="btn secondary" onclick="AppDesk.discussIndexPlan('${esc(sym)}','risk')" style="padding:3px 10px; font-size:10.5px; font-weight:700; color:var(--rose-light);">🛑 What invalidates this</button>
            <button class="btn secondary" onclick="AppDesk.discussIndexPlan('${esc(sym)}','levels')" style="padding:3px 10px; font-size:10.5px; font-weight:700; color:var(--cyan);">📍 Walk me through the triggers</button>
          </div>` : ''}
          ${idx ? this.renderIndexSetupBlock(idx, false) : '<div style="color:var(--text-muted); font-size:12px;">No index plan cached for this symbol yet.</div>'}
        </div>
        <div style="padding:10px 18px; border-top:1px solid var(--border); font-size:10px; color:var(--text-dim); line-height:1.5; flex:0 0 auto;">
          Levels come from today's regular trading session and live option prices. Conditional branches are preparation levels, not signals —
          a branch only counts once price reaches its trigger. Proof status is shown separately on each setup; treat unproven setups as paper-trade ideas.
        </div>
      </div>`;
    modal.style.display = 'flex';
  },

  // Hands the whole index plan read to Rev Chat so the user can discuss / price / poke holes in it.
  // Intraday GEX, VWAP/OR, and 0-2DTE marks move throughout RTH — refetch with force=true at click
  // time so the chat reasons from live intraday data (and knows explicitly when RTH is closed).
  async discussIndexPlan(sym, ask = 'discuss') {
    if (this._discussingIndexPlan) return;
    this._discussingIndexPlan = true;
    this.closeIndexPlanModal();
    if (window.AppChat) {
      if (window.AppChat.ensureChatOpen) window.AppChat.ensureChatOpen();
      if (window.AppChat.setRevChatFocus) window.AppChat.setRevChatFocus(sym);
    }
    const chatInput = document.getElementById('rev-chat-input');
    const prevPh = chatInput ? chatInput.placeholder : '';
    if (chatInput) chatInput.placeholder = `⏳ Fetching live ${sym} GEX & plan...`;

    try {
      let flow = null;
      const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
      const timer = ctrl ? setTimeout(() => ctrl.abort(), 8000) : null;
      try {
        const r = await fetch('/api/desk/etf-flow?force=true', ctrl ? { signal: ctrl.signal } : undefined);
        const d = r.ok ? await r.json() : null;
        if (d && d.matrix) {
          flow = d.matrix;
          this._etfFlowData = d.matrix;
          if (this._lastTodayData) this._lastTodayData.etf_flow = d.matrix;
        }
      } catch (e) {
      } finally {
        if (timer) clearTimeout(timer);
      }
      if (!flow) flow = this._etfFlowData || (this._lastTodayData && this._lastTodayData.etf_flow) || null;

      const rec = flow && ((flow.etfs && flow.etfs[sym]) || (flow.index_gex && flow.index_gex[sym])) || null;
      const idx = rec ? rec.index_setup : null;
      const gate = (idx && idx.timing_gate) || {};
      const ip = (idx && idx.intraday_plan) || {};
      const sp = (idx && idx.swing_plan) || {};
      const opp = (idx && idx.opportunity) || {};
      const session = (idx && idx.session) || 'n/a';
      const isRth = session === 'RTH';
      const f2 = (v) => v != null && !isNaN(Number(v)) ? `$${Number(v).toFixed(2)}` : null;

      const ctx = [
        `$${sym} ${idx && idx.spot != null ? f2(idx.spot) : '?'} · session ${session} · gate ${gate.label || gate.code || 'SESSION'}${idx && idx.asof_et ? ` · as of ${idx.asof_et}` : ''}`,
      ];

      // Live intraday / daily structure levels
      const structBits = [];
      if (idx && idx.vwap != null) structBits.push(`VWAP ${f2(idx.vwap)}`);
      if (idx && idx.or_defined && idx.or_low != null && idx.or_high != null) structBits.push(`OR ${f2(idx.or_low)}-${f2(idx.or_high)}`);
      if (idx && (idx.pdl != null || idx.pdh != null)) structBits.push(`PDL/PDH ${f2(idx.pdl) || '–'}/${f2(idx.pdh) || '–'}`);
      if (idx && (idx.lod != null || idx.hod != null)) structBits.push(`LOD/HOD ${f2(idx.lod) || '–'}/${f2(idx.hod) || '–'}`);
      if (idx && idx.rvol != null) {
        let rvolBit = `RVOL ${Number(idx.rvol).toFixed(1)}x`;
        if (idx.bar_rvol != null) rvolBit += `/5m ${Number(idx.bar_rvol).toFixed(1)}x`;
        if (idx.long_impulse_rvol != null) rvolBit += `/Limp ${Number(idx.long_impulse_rvol).toFixed(1)}x`;
        else if (idx.short_impulse_rvol != null) rvolBit += `/Simp ${Number(idx.short_impulse_rvol).toFixed(1)}x`;
        structBits.push(rvolBit);
      }
      if (idx && idx.trend_15m) structBits.push(`15m ${idx.trend_15m}`);
      if (idx && idx.iv_rank != null) structBits.push(`IVR ${Number(idx.iv_rank).toFixed(1)}%`);
      const vc = (idx && idx.vol_context) || {};
      if (vc.atm_iv_30d != null) structBits.push(`IV30 ${Number(vc.atm_iv_30d).toFixed(1)}%`);
      if (vc.hv30 != null) structBits.push(`HV30 ${Number(vc.hv30).toFixed(1)}%`);
      if (vc.iv_hv_spread != null) structBits.push(`IV-HV ${Number(vc.iv_hv_spread) >= 0 ? '+' : ''}${Number(vc.iv_hv_spread).toFixed(1)}pt`);
      if (vc.skew_25d_0dte != null) {
        const fdte = vc.front_dte != null ? `${vc.front_dte}DTE` : '0DTE';
        structBits.push(`${fdte} 25Δ skew ${Number(vc.skew_25d_0dte) >= 0 ? '+' : ''}${Number(vc.skew_25d_0dte).toFixed(1)}pt`);
      }
      if (vc.vix != null) structBits.push(`VIX ${Number(vc.vix).toFixed(2)}`);
      if (idx && idx.em && idx.em.priced && idx.em.dollar != null) {
        structBits.push(`EM ±$${Number(idx.em.dollar).toFixed(2)}${ip.em_used_pct != null ? ` (used ${Math.round(Number(ip.em_used_pct))}%)` : ''}`);
      }
      if (sp.sma200 != null) structBits.push(`SMA200 ${f2(sp.sma200)}`);
      if (sp.atr14 != null) structBits.push(`ATR14 $${Number(sp.atr14).toFixed(2)}`);
      if (structBits.length) ctx.push(`Structure: ${structBits.join(' · ')}`);

      // Real-time GEX (intraday-only regime & walls — fall back to 45DTE when 0-1DTE is UNKNOWN, tagged honestly outside RTH)
      const rawIg = rec && rec.intraday_gex;
      const igx = (rawIg && rawIg.regime && rawIg.regime !== 'UNKNOWN' ? rawIg : (rec && rec.gex)) || rawIg || {};
      const gexReg = igx.regime && igx.regime !== 'UNAVAILABLE' && igx.regime !== 'UNKNOWN' ? igx.regime : (ip.gex_bias || null);
      const flip = igx.gamma_flip ?? ip.gamma_flip;
      const pw = igx.put_wall ?? ip.put_wall;
      const cw = igx.call_wall ?? ip.call_wall;
      if (gexReg || flip != null || pw != null || cw != null) {
        const gBits = [];
        if (gexReg) gBits.push(gexReg);
        if (igx.net_gex_usd_per_1pct != null && igx.regime !== 'UNKNOWN' && igx.regime !== 'UNAVAILABLE') {
          gBits.push(`net $${(Number(igx.net_gex_usd_per_1pct) / 1e6).toFixed(1)}M/1%`);
        }
        if (flip != null) gBits.push(`flip ${f2(flip)}`);
        if (pw != null || cw != null) gBits.push(`walls P ${f2(pw) || '–'} / C ${f2(cw) || '–'}`);
        ctx.push(`Dealer GEX${isRth ? ' (live intraday)' : ' (last RTH snapshot — GEX & 0DTE tape only update during RTH)'}: ${gBits.join(' · ')}`);
      } else if (!isRth) {
        ctx.push('Dealer GEX: unavailable outside RTH (intraday GEX & 0DTE tape only run during RTH)');
      }

      // Live options tape sentiment when present
      const oflow = rec && rec.options_flow;
      const pcr = oflow && (oflow.put_to_call ?? oflow.put_call_ratio);
      if (oflow && (oflow.sentiment || pcr != null)) {
        ctx.push(`Options flow${isRth ? '' : ' (prior RTH)'}: ${oflow.sentiment || 'NEUTRAL'}${pcr != null ? ` · P/C ${Number(pcr).toFixed(2)}` : ''}`);
      }

      (idx && Array.isArray(idx.ai_summary) ? idx.ai_summary : []).forEach(b => {
        if (b && b.text) ctx.push(`${b.title}: ${b.text}`);
      });
      (idx && Array.isArray(idx.plain_summary) ? idx.plain_summary : []).forEach(b => {
        if (b && b.text) ctx.push(`Plain read — ${b.title}: ${b.text}`);
      });

      // Active RTH setup levels (TRIGGERED / ARMED / VWAP_RETEST) vs next-session branches
      const branches = Array.isArray(ip.branches) ? ip.branches : [];
      if (branches.length) {
        branches.forEach(b => {
          ctx.push(`Branch ${b.label}: entry $${b.entry}, stop $${b.stop}, T1 $${b.target_1}, ${b.rr}R`);
        });
      } else if (ip.entry != null || ip.retest_entry != null || ip.armed_entry != null) {
        const trigLbl = ip.state === 'TRIGGERED' ? `entry ${f2(ip.entry)}`
          : (ip.retest_entry != null ? `retest ${f2(ip.retest_entry)}` : `armed ${ip.armed_side || ''} ${f2(ip.armed_entry)}`.trim());
        ctx.push(`Intraday setup (${ip.state}${ip.setup_type ? ' ' + ip.setup_type : ''}): ${trigLbl}, stop ${f2(ip.stop) || '–'}, T1 ${f2(ip.target_1) || '–'}, R:R ${ip.rr ?? '–'}`);
      }

      const opt = (ip.option && (ip.option.priced || ip.option.why)) ? ip.option : (opp.option || ip.option);
      const optStruct = (opt && opt.structure) || opp.structure;
      if (opt && opt.priced) {
        const legs = opt.structure === 'IRON_CONDOR'
          ? (opt.legs_label || `${opt.put_long_strike}/${opt.put_short_strike}P · ${opt.call_short_strike}/${opt.call_long_strike}C`)
          : (opt.long_strike != null ? `${opt.long_strike}/${opt.short_strike}` : `${opt.strike}`);
        const mid = opt.mid ?? opt.mid_debit ?? opt.mid_credit;
        const maxLoss = opt.cost_usd ?? opt.max_loss;
        const g = opt.greeks;
        const gParts = g ? [
          g.delta != null ? `Δ ${g.delta}` : null,
          g.theta_usd != null ? `Θ $${Number(g.theta_usd).toFixed(0)}/d` : null,
          g.vega_usd != null ? `ν $${Number(g.vega_usd).toFixed(0)}/1%IV` : null,
        ].filter(Boolean) : [];
        const gTxt = gParts.length ? `, ${gParts.join(' · ')}` : '';
        ctx.push(`Option: ${optStruct} ${opt.expiration || ''} ${legs}${opt.dte != null ? ` (${opt.dte}DTE)` : ''}, mid $${mid != null ? Number(mid).toFixed(2) : '?'}${maxLoss != null ? `, max loss $${Number(maxLoss).toFixed(0)}` : ''}${opt.r_at_t1 != null ? `, R@T1 ${opt.r_at_t1}` : ''}${gTxt}`);
      } else if (opt && opt.why) {
        ctx.push(`Option: unpriced — ${opt.why}`);
      }
      const cpChat = (idx && idx.condor_plan) || {};
      if (cpChat.option && cpChat.option.priced && (cpChat.state === 'TRIGGERED' || cpChat.state === 'ARMED')) {
        const co = cpChat.option;
        ctx.push(`0DTE Condor (${cpChat.state}): IRON_CONDOR ${co.expiration || ''} ${co.legs_label || ''}, credit $${Number(co.mid_credit).toFixed(2)}, max profit $${Number(co.max_profit).toFixed(0)}, max loss $${Number(co.max_loss).toFixed(0)}, BE $${Number(co.lower_breakeven).toFixed(2)}-${Number(co.upper_breakeven).toFixed(2)}`);
      }

      const planCtx = ctx.join('\n');
      const sessionNote = isRth
        ? 'Market is in live RTH — ground your read in the live intraday GEX walls/flip, VWAP/OR tape, and live option bid/ask.'
        : `Session is ${session} (intraday GEX & 0DTE quotes only update during RTH) — treat this as conditional next-session prep off closing levels rather than after-hours wide option quotes.`;
      const prompts = {
        plain: `Here is the live $${sym} index plan read:\n${planCtx}\n\n${sessionNote} Explain this plan in plain, simple language for someone who is not a professional trader — what is happening, what to watch, and what the plan is. Use only the exact price levels given above; do not invent, round, or estimate any numbers.`,
        discuss: `Here is the live $${sym} index plan read:\n${planCtx}\n\n${sessionNote} Discuss this plan with me — does the setup make sense, and how would you work it?`,
        option: `Here is the live $${sym} index plan read:\n${planCtx}\n\n${sessionNote} Fetch the options chain for $${sym} and price/critique the suggested structure — is the debit fair, what fills would you work, and is there a better defined-risk structure for these levels?`,
        risk: `Here is the live $${sym} index plan read:\n${planCtx}\n\n${sessionNote} What invalidates this setup? Walk through where it goes wrong — level failures, GEX wall/flip traps, timing gate, vol regime — and what makes you stand aside.`,
        levels: `Here is the live $${sym} index plan read:\n${planCtx}\n\n${sessionNote} Walk me through the trigger levels — what confirms each trigger on RTH tape/RVOL, what price action between triggers means, and the exact order type you'd work.`,
      };
      if (window.AppChat && window.AppChat.openChatWithPrompt) {
        window.AppChat.openChatWithPrompt(prompts[ask] || prompts.discuss, sym);
      }
    } finally {
      if (chatInput && chatInput.placeholder.startsWith('⏳')) chatInput.placeholder = prevPh;
      this._discussingIndexPlan = false;
    }
  },

  // Window controls — mirrors the dossier modal: backdrop click / 🗕 docks it, ✕ kills it.
  closeIndexPlanModal(event) {
    if (event) event.stopPropagation();
    const modal = document.getElementById('index-plan-modal');
    if (modal) modal.style.display = 'none';
    const dock = document.getElementById('index-plan-dock');
    if (dock) dock.style.display = 'none';
  },

  minimizeIndexPlanModal() {
    const modal = document.getElementById('index-plan-modal');
    if (modal) modal.style.display = 'none';
    let dock = document.getElementById('index-plan-dock');
    if (!dock) {
      dock = document.createElement('div');
      dock.id = 'index-plan-dock';
      dock.className = 'minimized-dossier-dock';
      dock.style.bottom = '76px'; // sits above the dossier dock if both are minimized
      dock.onclick = () => this.restoreIndexPlanModal();
      document.body.appendChild(dock);
    }
    const sym = String(this._indexPlanSym || '').replace(/[<>&]/g, '');
    dock.innerHTML = `
      <div class="dock-content">
        <span class="dot pulse" style="background:var(--cyan-glow);"></span>
        <span class="dock-sym">${sym}</span>
        <span class="dock-title">Index Plan</span>
      </div>
      <div class="dock-actions" onclick="event.stopPropagation()">
        <button class="dock-btn" onclick="AppDesk.restoreIndexPlanModal()">🗖 Restore</button>
        <button class="dock-btn close-btn" onclick="AppDesk.closeIndexPlanModal(event)">✕</button>
      </div>`;
    dock.style.display = 'flex';
  },

  restoreIndexPlanModal() {
    const prevPre = (document.getElementById('index-pretrade-result') || {}).innerHTML || '';
    if (this._indexPlanSym) {
      this.openIndexPlanModal(this._indexPlanSym);
    } else {
      const dock = document.getElementById('index-plan-dock');
      if (dock) dock.style.display = 'none';
      const modal = document.getElementById('index-plan-modal');
      if (modal) modal.style.display = 'flex';
    }
    const pre = document.getElementById('index-pretrade-result');
    if (pre && prevPre) pre.innerHTML = prevPre;
  },

  async checkPreTrade(sym, side = 'LONG') {
    const el = document.getElementById('index-pretrade-result');
    if (!el) return;
    el.innerHTML = `<div style="padding:10px 14px; margin-bottom:10px; border:1px solid var(--border); border-radius:8px; font-size:11px; color:var(--text-muted);">⏳ Checking pre-trade permission for ${sym}...</div>`;
    try {
      const r = await fetch(`/api/desk/pre-trade-check?ticker=${encodeURIComponent(sym)}&side=${encodeURIComponent(side)}`);
      const d = r.ok ? await r.json() : null;
      if (!d) {
        el.innerHTML = `<div style="padding:10px 14px; margin-bottom:10px; border:1px solid var(--rose-light); border-radius:8px; font-size:11px; color:var(--rose-light);">Pre-trade check failed (server ${r.status || 'unreachable'}) — try again or check the server log.</div>`;
        return;
      }
      const escPre = (v) => String(v == null ? '' : v).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
      const ok = Boolean(d.permitted);
      const tone = ok ? 'var(--green)' : (d.verdict === 'NO_DATA' ? 'var(--text-dim)' : 'var(--rose-light)');
      const plan = d.plan || {};
      el.innerHTML = `
        <div style="padding:10px 14px; margin-bottom:12px; border:1px solid ${tone}; border-radius:8px; background:var(--bg-subtle); font-size:11px; line-height:1.5;">
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:4px;">
            <b style="color:${tone}; font-size:12px;">${escPre(d.verdict)}</b>
            <span style="color:var(--text-dim);">${escPre(d.ticker)} ${escPre(d.requested_side)} @ $${Number(d.spot || 0).toFixed(2)}</span>
          </div>
          <div style="color:var(--text-main);">${escPre(d.why || '')}</div>
          ${d.next_trigger ? `<div style="color:var(--cyan); margin-top:4px;"><b>Next:</b> ${escPre(d.next_trigger)}</div>` : ''}
          ${ok ? `<div style="margin-top:5px; font-family:var(--font-mono); color:var(--text-main);">
            ${escPre(plan.structure || 'SHARES')}${plan.option && plan.option.legs_label ? ` ${escPre(plan.option.legs_label)} · cr $${Number(plan.option.mid_credit).toFixed(2)}` : ''} · E ${escPre(plan.entry ?? '–')} · S ${escPre(plan.stop ?? '–')} · T1 ${escPre(plan.target_1 ?? '–')} · R:R ${escPre(plan.rr ?? '–')}
            ${plan.contracts != null ? ` · ${plan.contracts} contracts` : ''}${plan.shares != null ? ` · ${plan.shares} shares` : ''}
            ${plan.risk_usd != null ? ` · risk $${Number(plan.risk_usd).toFixed(0)}` : ''}
          </div>` : ''}
        </div>`;
    } catch (e) {
      el.innerHTML = `<div style="padding:10px 14px; margin-bottom:10px; border:1px solid var(--rose-light); border-radius:8px; font-size:11px; color:var(--rose-light);">Pre-trade check unreachable — is the web server running?</div>`;
    }
  },

  renderEtfFlowTab(flowData) {
    const activeData = flowData || this._etfFlowData || (this._lastTodayData && this._lastTodayData.etf_flow);
    if (!activeData || !activeData.etfs) {
      return `
        <div class="station-card" style="padding:32px; text-align:center; max-width:650px; margin:20px auto;">
          <div style="font-size:28px; margin-bottom:12px;">🌊</div>
          <div style="font-size:15px; font-weight:900; color:var(--text-main); margin-bottom:8px;">
            Big 4 Macro Flow &amp; Dealer Gamma Exposure (GEX)
          </div>
          <div style="font-size:12px; color:var(--text-muted); margin-bottom:18px; line-height:1.5;">
            Aggregating real-time options open interest, delta-neutral gamma inflection levels, and order flow sentiment across SPY, QQQ, IWM, and SMH.
          </div>
          <button class="btn btn-fetch-etf-flow" onclick="AppDesk.fetchEtfFlowNow(true)" style="padding:8px 20px; font-size:12px; font-weight:800;">
            🔄 Fetch Live Flow &amp; GEX Now
          </button>
        </div>
      `;
    }

    const flowObj = activeData;
    const regime = flowObj.master_regime || 'UNKNOWN';
    const summary = flowObj.master_summary || '';
    const semiLead = Number(flowObj.semi_lead_spread || 0);
    const breadthLead = Number(flowObj.breadth_lead_spread || 0);
    const etfs = flowObj.etfs || {};
    let flowAsOf = flowObj.as_of_et || '';
    if (!flowAsOf && flowObj.timestamp) {
      const dt = new Date(flowObj.timestamp);
      if (!isNaN(dt.getTime())) {
        flowAsOf = dt.toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', second: '2-digit' }) + ' ET';
      }
    }

    const meta = this.getRegimeMetadata(regime, flowObj);
    const intraCode = flowObj.intraday_regime || 'UNKNOWN';
    const intraSummary = flowObj.intraday_summary || '';
    const intraMeta = this.getRegimeMetadata(intraCode, { regime_config: flowObj.intraday_regime_config || {} });
    const hasIntra = intraCode && intraCode !== 'UNKNOWN';
    const sessList = Object.values(etfs).map(r => r && r.index_setup && r.index_setup.session).filter(Boolean);
    const isAnyRth = sessList.length ? sessList.includes('RTH') : (flowObj.is_rth !== undefined ? Boolean(flowObj.is_rth) : true);
    const primaryMeta = hasIntra ? intraMeta : meta;
    const regimeTone = primaryMeta.tone;
    const regimeBg = primaryMeta.bg;
    const regimeBorder = primaryMeta.border;
    const volScore = Math.max(0, Math.min(100, primaryMeta.volatility_score));

    const isLethal = primaryMeta.condor_verdict === 'LETHAL' || primaryMeta.condor_verdict === 'UNFAVORABLE';
    const isFavored = primaryMeta.condor_verdict === 'FAVORED';
    const condorTone = isLethal ? 'var(--rose-light)' : (isFavored ? 'var(--green)' : 'var(--amber)');
    const condorBg = isLethal ? 'rgba(244,63,94,0.12)' : (isFavored ? 'rgba(16,185,129,0.12)' : 'rgba(245,158,11,0.12)');
    const condorBorder = isLethal ? 'rgba(244,63,94,0.35)' : (isFavored ? 'rgba(16,185,129,0.35)' : 'rgba(245,158,11,0.35)');

    const prohibitedPills = (primaryMeta.prohibited || []).map(p =>
      `<span style="background:rgba(239,68,68,0.14); color:var(--rose-light); border:1px solid rgba(239,68,68,0.35); border-radius:4px; padding:2px 8px; font-size:10.5px; font-weight:800; font-family:var(--font-mono); white-space:nowrap; display:inline-flex; align-items:center; gap:4px;">✖ ${p}</span>`
    ).join(' ');

    const favoredPills = (primaryMeta.favored || []).map(p =>
      `<span style="background:rgba(16,185,129,0.14); color:var(--green); border:1px solid rgba(16,185,129,0.35); border-radius:4px; padding:2px 8px; font-size:10.5px; font-weight:800; font-family:var(--font-mono); white-space:nowrap; display:inline-flex; align-items:center; gap:4px;">✔ ${p}</span>`
    ).join(' ');

    const escHtml = (v) => String(v == null ? '' : v).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    const activeTrades = Array.isArray(flowObj.active_trades) ? flowObj.active_trades : [];
    const liveTradesCount = activeTrades.filter(t => t.state === 'TRIGGERED' || t.state === 'RE_ARMED').length;
    const tradesBoardHtml = activeTrades.length ? `
      <div style="background:var(--bg-card); border:1px solid rgba(6,182,212,0.35); border-radius:10px; padding:12px 14px; margin-bottom:12px; box-shadow:var(--shadow-card);">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <span style="font-size:15px;">🎯</span>
            <span style="font-size:11.5px; font-weight:900; letter-spacing:0.5px; color:var(--text-main); text-transform:uppercase;">ACTIVE INDEX TRADES — ALL HORIZONS (0DTE CONDORS · INTRADAY · SWING)</span>
            <span class="pill" style="font-size:9.5px; font-weight:900; padding:2px 8px; border:1px solid ${liveTradesCount > 0 ? 'var(--green)' : 'var(--cyan)'}; color:${liveTradesCount > 0 ? 'var(--green)' : 'var(--cyan)'};">
              ${liveTradesCount} LIVE · ${activeTrades.length - liveTradesCount} ARMED
            </span>
          </div>
          <span style="font-size:10px; color:var(--text-dim); font-family:var(--font-mono);">Click any row for full legs, pre-trade check &amp; Rev Chat</span>
        </div>
        <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(300px, 1fr)); gap:10px;">
          ${activeTrades.map(t => {
            const isLive = t.state === 'TRIGGERED' || t.state === 'RE_ARMED';
            const sideCol = t.side === 'CONDOR' ? '#67e8f9' : (t.side === 'SHORT' ? 'var(--rose-light)' : 'var(--green)');
            const stBorder = isLive ? sideCol : 'var(--border)';
            const pnlBits = [];
            if (t.pricing_text) pnlBits.push(escHtml(t.pricing_text));
            if (t.max_profit_usd != null) pnlBits.push(`+$${Number(t.max_profit_usd).toFixed(0)}`);
            if (t.max_loss_usd != null) pnlBits.push(`-$${Number(t.max_loss_usd).toFixed(0)}`);
            if (t.contracts != null) pnlBits.push(`${t.contracts} ct${t.contracts === 1 ? '' : 's'}`);
            if (t.rr != null) pnlBits.push(`${t.rr}R`);
            const mObj = t.measurement || {};
            const mSt = mObj.status || (t.measured ? 'MEASURED' : 'FORWARD_LOG');
            const mCol = mSt === 'MEASURED' ? 'var(--green)'
              : (mSt === 'MEASURED_NEGATIVE' ? 'var(--rose-light)'
                : (mSt === 'CONTEXT' ? 'var(--text-dim)' : 'var(--amber)'));
            const mTxt = mObj.badge || (t.measured ? 'MEASURED' : 'FWD LOG');
            return `
              <div onclick="AppDesk.openIndexPlanModal('${escHtml(t.symbol)}')"
                   style="cursor:pointer; background:var(--bg-main); border:1px solid ${stBorder}; border-radius:8px; padding:10px 12px; display:flex; flex-direction:column; gap:5px;">
                <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap;">
                  <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                    <span style="font-family:var(--font-mono); font-size:13px; font-weight:900; color:var(--cyan);">${escHtml(t.symbol)}</span>
                    <span class="pill" style="font-size:9px; font-weight:900; border:1px solid var(--border); color:var(--text-main); padding:1px 6px;">${escHtml(t.horizon || '')}</span>
                    <span class="pill" style="font-size:9px; font-weight:900; border:1px solid ${sideCol}; color:${sideCol}; padding:1px 6px;">${escHtml(t.state)} ${escHtml(t.side || '')}</span>
                  </div>
                  <span class="pill" style="font-size:8.5px; font-weight:900; border:1px solid ${mCol}; color:${mCol}; padding:1px 5px;" title="${escHtml(mObj.source || 'measurement registry')}">${escHtml(mTxt)}</span>
                </div>
                <div style="font-family:var(--font-mono); font-size:11px; font-weight:800; color:var(--text-main);">
                  ${escHtml(t.structure || '')}${t.legs_text ? ` · <span style="color:${sideCol};">${escHtml(t.legs_text)}</span>` : ''}${t.expiration ? ` <span style="color:var(--text-dim); font-size:10px;">(${escHtml(t.expiration)})</span>` : ''}
                </div>
                ${pnlBits.length ? `<div style="font-family:var(--font-mono); font-size:10.5px; color:#c084fc; font-weight:700;">${pnlBits.join(' · ')}</div>` : ''}
                <div style="font-family:var(--font-mono); font-size:10px; color:var(--text-muted);">
                  E: ${escHtml(t.entry_text || '–')} · S: ${escHtml(t.stop_text || '–')} · T: ${escHtml(t.target_text || '–')}
                </div>
                ${t.time_box ? `<div style="font-size:9.5px; color:var(--amber); font-family:var(--font-mono);">⏱️ ${escHtml(t.time_box)}</div>` : ''}
              </div>`;
          }).join('')}
        </div>
      </div>` : '';

    const cardNames = {
      SPY: 'S&P 500 Macro Anchor',
      QQQ: 'Nasdaq 100 Tech Engine',
      IWM: 'Russell 2000 Breadth',
      SMH: 'Semiconductor Bellwether',
    };

    const cardsHtml = ['SPY', 'QQQ', 'IWM', 'SMH'].map(sym => {
      const e = etfs[sym] || {};
      const spot = Number(e.spot || 0);
      const chg = Number(e.change_pct_1d || 0);
      const isUp = chg >= 0;
      const g = e.gex || {};
      const ig = e.intraday_gex || {};
      const hasIg = ig.regime && ig.regime !== 'UNKNOWN';
      const gRegime = g.regime || 'UNKNOWN';
      const igRegime = ig.regime || 'UNKNOWN';
      const flip = g.gamma_flip != null ? Number(g.gamma_flip) : null;
      const cw = g.call_wall != null ? Number(g.call_wall) : null;
      const pw = g.put_wall != null ? Number(g.put_wall) : null;
      const iflip = ig.gamma_flip != null ? Number(ig.gamma_flip) : null;
      const icw = ig.call_wall != null ? Number(ig.call_wall) : null;
      const ipw = ig.put_wall != null ? Number(ig.put_wall) : null;
      // options_flow is the ONLY source for chain sentiment: a null snapshot renders
      // honest "unavailable" -- never equity quote pressure disguised as put/call flow.
      const opt = e.options_flow || null;
      const hasOpt = !!(opt && opt.sentiment);
      const isClosedSession = !!(e.index_setup && e.index_setup.session && e.index_setup.session !== 'RTH');
      const optStaleTag = hasOpt ? (opt.stale ? ' · stale' : (isClosedSession ? ' · prior RTH' : '')) : '';
      const optSent = hasOpt ? opt.sentiment : null;
      const putToCall = hasOpt && opt.put_to_call != null ? Number(opt.put_to_call).toFixed(2) : null;
      const callPct = hasOpt && opt.call_pct != null ? opt.call_pct : null;
      const putPct = hasOpt && opt.put_pct != null ? opt.put_pct : null;
      const callPremM = opt && opt.call_premium ? (opt.call_premium / 1e6).toFixed(1) : null;
      const putPremM = opt && opt.put_premium ? (opt.put_premium / 1e6).toFixed(1) : null;

      let flowTone = 'var(--text-dim)';
      let flowLabel = '⚪ Chain Flow Unavailable';
      if (hasOpt) {
        flowLabel = putToCall ? `⚪ Two-Way Chain (P/C ${putToCall})` : `⚪ Two-Way Chain`;
        if (optSent === 'Bullish') {
          flowTone = 'var(--green)';
          flowLabel = putToCall ? `🟢 Call-Heavy Chain (P/C ${putToCall})` : '🟢 Call-Heavy Chain';
        } else if (optSent === 'Bearish') {
          flowTone = 'var(--rose-light)';
          flowLabel = putToCall ? `🔴 Put-Heavy Chain (P/C ${putToCall})` : '🔴 Put-Heavy Chain';
        }
        flowLabel += optStaleTag;
      }

      let flipDistanceHtml = '';
      if (flip && spot > 0) {
        const distPct = ((spot - flip) / flip) * 100;
        const above = distPct >= 0;
        flipDistanceHtml = `
          <div style="font-size:11px; margin-top:2px; font-family:var(--font-mono); color:${above ? 'var(--green)' : 'var(--rose-light)'};">
            ${above ? '▲ +' : '▼ '}${distPct.toFixed(2)}% ${above ? 'Above' : 'Below'} Flip
          </div>
        `;
      }

      return `
        <div class="station-card" style="background:var(--bg-main); border:1px solid var(--border); border-radius:10px; padding:16px 18px; display:flex; flex-direction:column; gap:12px; box-shadow:var(--shadow-card); transition:all 0.15s ease;">
          <div style="display:flex; justify-content:space-between; align-items:flex-start; border-bottom:1px solid var(--border); padding-bottom:10px;">
            <div>
              <div style="display:flex; align-items:center; gap:8px;">
                <a href="/options-flow/${sym}" target="_blank" onclick="return AppDesk.handleOptionsFlowClick(event, '${sym}')" style="font-family:var(--font-mono); font-size:18px; font-weight:900; color:var(--cyan); cursor:pointer; text-decoration:underline; text-decoration-color:rgba(6,182,212,0.4); text-underline-offset:3px;" title="Click for ${sym} modal (or Ctrl/Cmd+Click for dedicated page)">${sym}</a>
                <span style="font-size:10px; color:var(--text-muted); font-weight:700;">${cardNames[sym] || ''}</span>
              </div>
              <div style="display:flex; align-items:baseline; gap:8px; margin-top:4px;">
                <span style="font-family:var(--font-display); font-size:20px; font-weight:900; color:var(--text-main);">$${spot.toFixed(2)}</span>
                <span style="font-family:var(--font-mono); font-size:12px; font-weight:800; color:${e.change_pct_1d != null ? (isUp ? 'var(--green)' : 'var(--rose-light)') : 'var(--text-dim)'};">
                  ${e.change_pct_1d != null ? `${isUp ? '+' : ''}${chg.toFixed(2)}%${e.is_extended_hours ? ' EXT' : ''}` : '—'}
                </span>
              </div>
            </div>
            <div style="text-align:right; display:flex; flex-direction:column; align-items:flex-end; gap:4px;">
              <span class="pill" style="font-size:9.5px; font-weight:800; border:1px solid ${flowTone}; color:${flowTone}; padding:1px 6px;" title="Cumulative session option-chain volume & premium (not OPRA sweep tape)">
                ${flowLabel}
              </span>
            </div>
          </div>

          <!-- Options Chain Session Volume Meter (Calls vs Puts, cumulative strike volume) -->
          <div>
            ${hasOpt ? `
            <div style="display:flex; justify-content:space-between; font-size:9.5px; font-weight:800; color:var(--text-muted); margin-bottom:4px; font-family:var(--font-mono);">
              <span style="color:var(--green);">CALLS: ${callPct}% ${callPremM ? `($${callPremM}M)` : ''}</span>
              <span style="color:var(--text-main); font-weight:900;">${putToCall ? `P/C: ${putToCall}` : 'CHAIN FLOW'}</span>
              <span style="color:var(--rose-light);">PUTS: ${putPct}% ${putPremM ? `($${putPremM}M)` : ''}</span>
            </div>
            <div style="width:100%; height:7px; background:var(--bg-subtle); border-radius:3.5px; overflow:hidden; display:flex;">
              <div style="width:${callPct}%; height:100%; background:var(--green); transition:width 0.3s;" title="Calls: ${callPct}% ${callPremM ? `($${callPremM}M)` : ''}"></div>
              <div style="width:${putPct}%; height:100%; background:var(--rose-light); transition:width 0.3s;" title="Puts: ${putPct}% ${putPremM ? `($${putPremM}M)` : ''}"></div>
            </div>` : `
            <div style="display:flex; justify-content:space-between; font-size:9.5px; font-weight:800; color:var(--text-muted); margin-bottom:4px; font-family:var(--font-mono);">
              <span>CHAIN FLOW</span>
              <span style="color:var(--text-dim);">option chain snapshot unavailable</span>
            </div>
            <div style="width:100%; height:7px; background:var(--bg-subtle); border-radius:3.5px;"></div>`}
          </div>

          <!-- Gamma Profile (0DTE + 45DTE GEX) -->
          <div style="background:var(--bg-surface); border:1px solid var(--border-subtle); border-radius:8px; padding:10px 12px; font-size:11px;">
            ${hasIg ? `
            <div style="padding-bottom:8px; margin-bottom:8px; border-bottom:1px dashed var(--border-subtle);">
              <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:4px;">
                <span style="font-size:9px; font-weight:900; letter-spacing:0.5px; color:var(--cyan);">0DTE / 1DTE GEX</span>
                <span class="pill ${igRegime === 'LONG_GAMMA' ? 'green' : (igRegime === 'SHORT_GAMMA' ? 'red' : '')}" style="font-size:9.5px; font-weight:800;">
                  ${igRegime}
                </span>
              </div>
              <div style="display:flex; justify-content:space-between; align-items:baseline; font-family:var(--font-mono); font-size:10.5px;">
                <span>Flip: <b>${iflip != null ? `$${iflip.toFixed(2)}` : 'None'}</b></span>
                <span>P: <b style="color:var(--green);">${ipw != null ? `$${ipw.toFixed(1)}` : '–'}</b> · C: <b style="color:var(--rose-light);">${icw != null ? `$${icw.toFixed(1)}` : '–'}</b></span>
              </div>
              ${(ipw != null && icw != null && ipw < icw) ? `<div style="font-size:9.5px; color:var(--cyan); margin-top:2px; font-family:var(--font-mono); font-weight:800;">0DTE Condor Box: $${ipw.toFixed(1)} – $${icw.toFixed(1)}</div>` : ''}
            </div>` : ''}
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <span style="font-size:9px; font-weight:900; letter-spacing:0.5px; color:var(--text-dim);">45DTE SWING GEX</span>
              <span class="pill ${gRegime === 'LONG_GAMMA' ? 'green' : (gRegime === 'SHORT_GAMMA' ? 'red' : '')}" style="font-size:9.5px; font-weight:800;">
                ${gRegime}
              </span>
            </div>
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
              <div>
                <div style="font-size:9px; color:var(--text-muted); font-weight:800;">SWING FLIP</div>
                <div style="font-size:13px; font-weight:900; font-family:var(--font-mono); color:var(--text-main);">
                  ${flip != null ? `$${flip.toFixed(2)}` : 'None'}
                </div>
                ${flipDistanceHtml}
              </div>
              <div>
                <div style="font-size:9px; color:var(--text-muted); font-weight:800;">WALLS (CALL / PUT)</div>
                <div style="font-size:11px; font-weight:800; font-family:var(--font-mono); color:var(--text-main); margin-top:2px;">
                  <span style="color:var(--rose-light);">C: $${cw != null ? cw.toFixed(1) : '–'}</span><br>
                  <span style="color:var(--green);">P: $${pw != null ? pw.toFixed(1) : '–'}</span>
                </div>
                ${(pw != null && cw != null && pw < cw) ? `<div style="font-size:9.5px; color:var(--text-dim); margin-top:3px; font-family:var(--font-mono); font-weight:700;">45d Box: $${pw.toFixed(0)} – $${cw.toFixed(0)}</div>` : ''}
              </div>
            </div>
          </div>

          <!-- Index Structure & Trade Plan (VWAP / OR / PDH-PDL / EM / timing gate / swing) -->
          ${this.renderIndexSetupBlock(e.index_setup, true)}

          <!-- Bottom Direct Launcher to Options Flow Modal -->
          <a href="/options-flow/${sym}" target="_blank" class="btn" style="width:100%; font-size:11px; font-weight:800; padding:6px 10px; background:linear-gradient(135deg, rgba(124,58,237,0.18), rgba(6,182,212,0.18)); border:1px solid rgba(6,182,212,0.4); color:var(--text-main); cursor:pointer; border-radius:6px; display:flex; align-items:center; justify-content:center; gap:6px; margin-top:2px; text-decoration:none;" onclick="return AppDesk.handleOptionsFlowClick(event, '${sym}')" title="Click for ${sym} modal (or Ctrl/Cmd+Click for dedicated page)">
            <span>⚡ ${sym} Options Chain &amp; Session Flow</span>
          </a>
        </div>
      `;
    }).join('');

    // Cash-index gamma strip (SPX/NDX): the deepest dealer-gamma books in the world.
    // GEX-only sidecar — cash indexes print no volume, so no flow tape or OR/VWAP structure exists.
    const indexGex = flowObj.index_gex || {};
    const cashNames = { SPX: 'S&P 500 Cash Index', NDX: 'Nasdaq 100 Cash Index' };
    const cashStripHtml = (flowObj.index_gex && Object.keys(indexGex).length) ? `
      <div style="background:var(--bg-card); border:1px solid rgba(124,58,237,0.35); border-radius:10px; padding:12px 14px; box-shadow:var(--shadow-card);">
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px;">
          <span style="font-size:14px;">🏛️</span>
          <span style="font-size:11px; font-weight:900; letter-spacing:0.5px; color:var(--text-main); text-transform:uppercase;">CASH INDEX GAMMA (SPX · NDX) — deepest dealer book, descriptive only</span>
          <span style="font-size:9.5px; color:var(--text-dim); font-family:var(--font-mono);">SPX adds price-only OR/GEX/swing plans (no volume tape — VWAP/RVOL n/a) · NDX levels only</span>
        </div>
        <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(300px, 1fr)); gap:10px;">
          ${['SPX', 'NDX'].map(sym => {
            const ix = indexGex[sym] || null;
            if (!ix) {
              return `
                <div style="background:var(--bg-main); border:1px dashed var(--border); border-radius:8px; padding:10px 12px; font-size:10.5px; color:var(--text-dim); font-family:var(--font-mono);">
                  <b style="color:var(--cyan);">${sym}</b> ${cashNames[sym]} — chain unavailable
                </div>`;
            }
            const xspot = Number(ix.spot || 0);
            const xChg = ix.change_pct_1d != null ? Number(ix.change_pct_1d) : null;
            const xg = ix.gex || {};
            const xig = ix.intraday_gex || {};
            const xHasIg = xig.regime && xig.regime !== 'UNKNOWN';
            const xGRegime = xg.regime || 'UNKNOWN';
            const xIgRegime = xig.regime || 'UNKNOWN';
            const xflip = xg.gamma_flip != null ? Number(xg.gamma_flip) : null;
            const xcw = xg.call_wall != null ? Number(xg.call_wall) : null;
            const xpwn = xg.put_wall != null ? Number(xg.put_wall) : null;
            const xiflip = xig.gamma_flip != null ? Number(xig.gamma_flip) : null;
            const xicw = xig.call_wall != null ? Number(xig.call_wall) : null;
            const xipw = xig.put_wall != null ? Number(xig.put_wall) : null;
            const xDist = (xflip && xspot > 0) ? ((xspot - xflip) / xflip) * 100 : null;
            const xPillCls = (r) => r === 'LONG_GAMMA' ? 'green' : (r === 'SHORT_GAMMA' ? 'red' : '');
            const xLowTip = (o) => (o.low_confidence ? `Low confidence (raw sign ${o.raw_regime || '?'}): ${(o.confidence_reasons || []).join('; ')}` : '').replace(/"/g, '&quot;');
            const xPillTxt = (r, o) => r === 'LOW_CONFIDENCE' ? `LOW CONF (${(o.raw_regime || '?').replace('_GAMMA', '')})` : r;
            return `
              <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 12px; display:flex; flex-direction:column; gap:6px;">
                <div style="display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:6px;">
                  <div style="display:flex; align-items:baseline; gap:7px;">
                    ${ix.index_setup
                      ? `<span onclick="AppDesk.openIndexPlanModal('${sym}')" style="font-family:var(--font-mono); font-size:13px; font-weight:900; color:var(--cyan); cursor:pointer; text-decoration:underline; text-decoration-color:rgba(6,182,212,0.4); text-underline-offset:3px;" title="Open ${sym} Index Structure &amp; Trade Plan">${sym}</span>`
                      : `<span style="font-family:var(--font-mono); font-size:13px; font-weight:900; color:var(--cyan);">${sym}</span>`}
                    <span style="font-size:9.5px; color:var(--text-muted); font-weight:700;">${cashNames[sym]}</span>
                    ${ix.gex_stale ? '<span class="pill" style="font-size:8.5px; font-weight:800; border:1px solid var(--amber); color:var(--amber); padding:0 5px;">STALE</span>' : ''}
                  </div>
                  <div style="display:flex; align-items:baseline; gap:6px; font-family:var(--font-mono);">
                    <span style="font-size:14px; font-weight:900; color:var(--text-main);">${xspot > 0 ? xspot.toFixed(2) : '—'}</span>
                    ${xChg != null ? `<span style="font-size:11px; font-weight:800; color:${xChg >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${xChg >= 0 ? '+' : ''}${xChg.toFixed(2)}%</span>` : ''}
                  </div>
                </div>
                ${xHasIg ? `
                <div style="display:flex; justify-content:space-between; align-items:center; font-family:var(--font-mono); font-size:10.5px;">
                  <span style="font-size:9px; font-weight:900; letter-spacing:0.5px; color:var(--cyan);">0-1 DTE</span>
                  <span class="pill ${xPillCls(xIgRegime)}" style="font-size:9px; font-weight:800;" title="${xLowTip(xig)}">${xPillTxt(xIgRegime, xig)}</span>
                  <span>Flip: <b>${xiflip != null ? xiflip.toFixed(0) : 'None'}</b></span>
                  <span>P: <b style="color:var(--green);">${xipw != null ? xipw.toFixed(0) : '–'}</b> · C: <b style="color:var(--rose-light);">${xicw != null ? xicw.toFixed(0) : '–'}</b></span>
                </div>` : ''}
                <div style="display:flex; justify-content:space-between; align-items:center; font-family:var(--font-mono); font-size:10.5px;">
                  <span style="font-size:9px; font-weight:900; letter-spacing:0.5px; color:var(--text-dim);">45 DTE</span>
                  <span class="pill ${xPillCls(xGRegime)}" style="font-size:9px; font-weight:800;" title="${xLowTip(xg)}">${xPillTxt(xGRegime, xg)}</span>
                  <span>Flip: <b>${xflip != null ? xflip.toFixed(0) : 'None'}</b></span>
                  <span>P: <b style="color:var(--green);">${xpwn != null ? xpwn.toFixed(0) : '–'}</b> · C: <b style="color:var(--rose-light);">${xcw != null ? xcw.toFixed(0) : '–'}</b></span>
                </div>
                ${xDist != null ? `
                <div style="font-size:10px; font-family:var(--font-mono); font-weight:800; color:${xDist >= 0 ? 'var(--green)' : 'var(--rose-light)'};">
                  ${xDist >= 0 ? '▲ +' : '▼ '}${xDist.toFixed(2)}% ${xDist >= 0 ? 'above' : 'below'} 45DTE flip${(xpwn != null && xcw != null && xpwn < xcw) ? ` · box ${xpwn.toFixed(0)}–${xcw.toFixed(0)}` : ''}
                </div>` : ''}
                ${ix.index_setup ? this.renderIndexSetupBlock(ix.index_setup, true) : ''}
              </div>`;
          }).join('')}
        </div>
      </div>` : '';

    return `
      <div style="display:flex; flex-direction:column; gap:16px;">
        <!-- Master Regime Hero Card -->
        <div style="background:${regimeBg}; border:1px solid ${regimeBorder}; border-radius:12px; padding:18px 22px;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:12px;">
            <div style="display:flex; align-items:center; gap:12px;">
              <span style="font-size:28px;">${primaryMeta.icon}</span>
              <div>
                <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                  <span style="font-size:10px; font-weight:900; letter-spacing:0.8px; color:var(--text-muted); text-transform:uppercase;">${hasIntra ? (isAnyRth ? '0DTE INTRADAY REGIME' : '0-1DTE NEXT-SESSION GAMMA') : 'MASTER MARKET REGIME'}</span>
                  <span class="pill" style="font-size:9.5px; font-weight:800; padding:2px 7px; color:${regimeTone}; border:1px solid ${regimeBorder}; background:${regimeBg};">
                    ${primaryMeta.badge}
                  </span>
                  ${hasIntra ? `<span class="pill" style="font-size:9.5px; font-weight:800; padding:2px 7px; color:${meta.tone}; border:1px solid ${meta.border}; background:${meta.bg};" title="${escHtml(summary)}">45DTE Swing: ${meta.icon} ${escHtml(meta.short)}</span>` : ''}
                  ${flowAsOf ? `<span style="font-size:10px; color:var(--text-dim); font-family:var(--font-mono);">${isAnyRth ? 'live' : 'snapshot'} · ${flowAsOf}</span>` : ''}
                </div>
                <div style="font-size:20px; font-weight:900; color:${regimeTone}; font-family:var(--font-display); letter-spacing:0.5px; margin-top:2px;">
                  ${primaryMeta.name}
                </div>
              </div>
            </div>
            <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
              <!-- Quick Options Flow Modal Triggers -->
              <div style="display:flex; align-items:center; gap:4px; background:var(--bg-main); border:1px solid var(--border); padding:3px 8px; border-radius:8px;">
                <span style="font-size:10px; font-weight:800; color:#c084fc; text-transform:uppercase; letter-spacing:0.4px;">⚡ Options Flow Tape:</span>
                <a href="/options-flow/SPY" target="_blank" class="btn secondary" style="font-size:10px; font-weight:800; padding:2px 7px; color:var(--cyan); border-color:rgba(6,182,212,0.3); text-decoration:none;" onclick="return AppDesk.handleOptionsFlowClick(event, 'SPY')" title="Open SPY Options Flow (Ctrl/Cmd+Click for new tab)">SPY</a>
                <a href="/options-flow/QQQ" target="_blank" class="btn secondary" style="font-size:10px; font-weight:800; padding:2px 7px; color:var(--cyan); border-color:rgba(6,182,212,0.3); text-decoration:none;" onclick="return AppDesk.handleOptionsFlowClick(event, 'QQQ')" title="Open QQQ Options Flow (Ctrl/Cmd+Click for new tab)">QQQ</a>
                <a href="/options-flow/IWM" target="_blank" class="btn secondary" style="font-size:10px; font-weight:800; padding:2px 7px; color:var(--cyan); border-color:rgba(6,182,212,0.3); text-decoration:none;" onclick="return AppDesk.handleOptionsFlowClick(event, 'IWM')" title="Open IWM Options Flow (Ctrl/Cmd+Click for new tab)">IWM</a>
                <a href="/options-flow/SMH" target="_blank" class="btn secondary" style="font-size:10px; font-weight:800; padding:2px 7px; color:var(--cyan); border-color:rgba(6,182,212,0.3); text-decoration:none;" onclick="return AppDesk.handleOptionsFlowClick(event, 'SMH')" title="Open SMH Options Flow (Ctrl/Cmd+Click for new tab)">SMH</a>
              </div>
              <div style="display:flex; gap:10px; font-family:var(--font-mono); font-size:11px; background:var(--bg-main); border:1px solid var(--border); padding:6px 12px; border-radius:8px;">
                <span>SMH vs QQQ: <b style="color:${semiLead >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${semiLead >= 0 ? '+' : ''}${semiLead.toFixed(2)}%</b></span>
                <span style="color:var(--border);">|</span>
                <span>IWM vs SPY: <b style="color:${breadthLead >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${breadthLead >= 0 ? '+' : ''}${breadthLead.toFixed(2)}%</b></span>
              </div>
              <button class="btn secondary btn-fetch-etf-flow" style="font-size:11px; padding:6px 14px; font-weight:800;" onclick="AppDesk.fetchEtfFlowNow(true)">
                🔄 Refresh Flow
              </button>
            </div>
          </div>

          <div style="font-size:13px; color:var(--text-main); font-weight:600; line-height:1.5; margin-bottom:14px;">
            ${escHtml(hasIntra ? intraSummary : summary)}
            ${hasIntra && summary ? `<div style="font-size:11px; color:var(--text-muted); font-weight:500; margin-top:3px;">45DTE Swing Context: ${escHtml(summary)}</div>` : ''}
          </div>

          ${tradesBoardHtml}

          <!-- Volatility & Range Expansion Spectrum Meter -->
          <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 14px; margin-bottom:14px;">
            <div style="display:flex; justify-content:space-between; align-items:center; font-size:10.5px; font-weight:800; margin-bottom:6px; font-family:var(--font-mono);">
              <span style="color:var(--cyan);">🎯 RANGE-BOUND (+GEX)</span>
              <span style="color:${regimeTone}; font-weight:900;">VOLATILITY REGIME: ${primaryMeta.volatility_label}</span>
              <span style="color:var(--rose-light);">⚡ RANGE EXPANSION (-GEX)</span>
            </div>
            <div style="position:relative; width:100%; height:8px; background:linear-gradient(90deg, #0284c7 0%, #059669 25%, #d97706 60%, #dc2626 100%); border-radius:4px; overflow:visible;">
              <div style="position:absolute; top:-4px; left:calc(${volScore}% - 8px); width:16px; height:16px; border-radius:50%; background:#ffffff; border:3px solid ${regimeTone}; box-shadow:0 0 10px ${regimeTone}; transition:left 0.3s;" title="Current Volatility Mode: ${volScore}% Expansion"></div>
            </div>
            <div style="display:flex; justify-content:space-between; font-size:9.5px; color:var(--text-dim); margin-top:6px; font-family:var(--font-mono);">
              <span>Mean-Reversion · Condors Safe</span>
              <span>Inflection Test</span>
              <span>Breakout Acceleration · Condors Get Crushed</span>
            </div>
          </div>

          <!-- Options Strategy Suitability Box (The Condor Guard) -->
          <div style="background:var(--bg-card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; display:flex; flex-direction:column; gap:10px; box-shadow:var(--shadow-card);">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:16px;">♟️</span>
                <span style="font-size:11.5px; font-weight:900; letter-spacing:0.5px; color:var(--text-main); text-transform:uppercase;">DESCRIPTIVE REGIME CONTEXT (UNMEASURED — NOT A GATE)</span>
              </div>
              <span class="pill" style="font-size:10px; font-weight:900; padding:3px 10px; border:1px solid ${condorBorder}; background:${condorBg}; color:${condorTone};">
                ${primaryMeta.condor_badge}
              </span>
            </div>

            <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr)); gap:12px;">
              <!-- Prohibited / Redlight Strategies -->
              <div style="background:rgba(239,68,68,0.06); border:1px solid rgba(239,68,68,0.22); border-radius:8px; padding:10px 12px;">
                <div style="font-size:10.5px; font-weight:900; color:var(--rose-light); text-transform:uppercase; margin-bottom:6px; display:flex; align-items:center; gap:6px;">
                  <span>HEADWIND STRUCTURES:</span>
                </div>
                <div style="display:flex; gap:6px; flex-wrap:wrap; margin-bottom:8px;">
                  ${prohibitedPills || '<span style="font-size:11px; color:var(--text-dim);">None flagged</span>'}
                </div>
                <div style="font-size:11px; color:var(--text-muted); line-height:1.45;">
                  <b style="color:var(--text-main);">Mechanics:</b> ${primaryMeta.prohibited_why}
                </div>
              </div>

              <!-- Favored / Greenlight Strategies -->
              <div style="background:rgba(16,185,129,0.06); border:1px solid rgba(16,185,129,0.22); border-radius:8px; padding:10px 12px;">
                <div style="font-size:10.5px; font-weight:900; color:var(--green); text-transform:uppercase; margin-bottom:6px; display:flex; align-items:center; gap:6px;">
                  <span>ALIGNED STRUCTURES:</span>
                </div>
                <div style="display:flex; gap:6px; flex-wrap:wrap; margin-bottom:8px;">
                  ${favoredPills || '<span style="font-size:11px; color:var(--text-dim);">Evaluate individual merit</span>'}
                </div>
                <div style="font-size:11px; color:var(--text-muted); line-height:1.45;">
                  <b style="color:var(--text-main);">Context:</b> ${primaryMeta.tactical_rule}
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 4 Live ETF Cards Grid -->
        <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr)); gap:14px;">
          ${cardsHtml}
        </div>

        ${cashStripHtml}

        <!-- Institutional Cheat Sheet -->
        <details style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:10px; padding:10px 18px; font-size:11.5px; color:var(--text-muted); line-height:1.6;">
          <summary style="cursor:pointer; color:var(--text-main); font-size:12px; font-weight:700;">Institutional Dealer Mechanics (Glossary)</summary>
          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:14px; margin-top:8px;">
            <div>
              <b style="color:var(--green);">• +GEX (Long Gamma):</b> Market makers buy dips and sell rips to re-hedge delta. Dampens volatility. High failure rate for aggressive breakout scalps; favors mean-reversion at Put Walls.
            </div>
            <div>
              <b style="color:var(--rose-light);">• -GEX (Short Gamma):</b> Market makers must sell delta into dropping prices and buy into rising prices. Amplifies volatility. Trend breakouts run violently; stop cascades trigger quickly.
            </div>
            <div>
              <b style="color:var(--cyan-light);">• Semi Lead / Divergence:</b> When SMH leads QQQ (${semiLead >= 0 ? 'Currently Leading' : 'Currently Lagging'}), tech setups have institutional backing. When SMH lags, tech rallies are fragile distribution.
            </div>
          </div>
        </details>
      </div>
    `;
  },

  renderRegimeStrip(regime) {
    if (!regime || !regime.available) return '';
    const fg = regime.fear_greed || null;
    const vix = regime.vix || null;
    const tide = regime.tide || null;
    const breadth = regime.breadth || {};
    const moversRaw = regime.movers || {};
    // A feed can hand back a list with null holes; every row must be a real object.
    const _clean = (a) => (Array.isArray(a) ? a.filter(m => m && typeof m === 'object') : []);
    const movers = {
      universe_size: moversRaw.universe_size || 0,
      drops: _clean(moversRaw.drops),
      spikes: _clean(moversRaw.spikes),
      alerts: _clean(moversRaw.alerts),
    };
    const drops = movers.drops || [];
    const spikes = movers.spikes || [];
    const drastic = movers.alerts || [];

    const gauge = (score) => {
      const pct = Math.max(2, Math.min(98, score));
      const tone = score >= 75 ? 'var(--rose-light)' : score >= 55 ? 'var(--green)' : score >= 45 ? 'var(--amber)' : score >= 25 ? 'var(--cyan)' : 'var(--cyan-glow)';
      return `<div style="width:104px;">
        <div style="position:relative; height:7px; background:linear-gradient(90deg, var(--cyan-glow), var(--cyan), var(--amber), var(--green), var(--rose-light)); border-radius:4px; overflow:hidden;">
          <div style="position:absolute; top:-3px; left:calc(${pct}% - 1.5px); width:3px; height:13px; background:var(--text-main); border-radius:2px; box-shadow:0 0 4px rgba(0,0,0,0.6);"></div>
        </div>
        <div style="display:flex; justify-content:space-between; font-size:8px; font-family:var(--font-mono); color:var(--text-dim); margin-top:3px;"><span>FEAR</span><span>GREED</span></div>
        <div style="font-size:10px; color:${tone}; font-weight:800; margin-top:2px;">${fg ? (fg.flag || '').split('—')[0].trim() : ''}</div>
      </div>`;
    };

    const moverChip = (m) => {
      const up = (m.chg_pct || 0) >= 0;
      const tone = m.drastic ? (up ? 'var(--green)' : 'var(--rose-light)') : 'var(--amber)';
      return `<span style="display:inline-flex; align-items:center; gap:5px; background:var(--bg-main); border:1px solid ${m.drastic ? tone : 'var(--border)'}; border-radius:6px; padding:3px 8px; font-size:10.5px; font-family:var(--font-mono); cursor:pointer;" title="${(m.ticker || '')} ${up ? '+' : ''}${(m.chg_pct || 0)}% | $${m.price || 0} | vol ${((m.volume || 0)).toLocaleString()}${m.held ? ' | YOU HOLD THIS' : ''} | Click to focus chat" onclick="AppChat.askRevChat('${m.ticker}$')">
        <b style="color:var(--cyan-glow);">${m.ticker || '?'}</b>
        <b style="color:${tone};">${up ? '+' : ''}${(m.chg_pct || 0)}%</b>
        ${m.drastic ? '<span style="font-size:9px;">⚡</span>' : ''}
        ${m.held ? '<span style="font-size:8.5px; color:var(--green); font-weight:800;">HELD</span>' : ''}
      </span>`;
    };

    return `
    <div class="station-card" style="padding:12px 18px; border-left:4px solid var(--purple); background:linear-gradient(180deg, rgba(168,85,247,0.05) 0%, var(--bg-surface) 100%);">
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">

        <div style="display:flex; align-items:center; gap:10px;">
          <div style="font-size:18px;">📡</div>
          <div>
            <div style="font-size:13px; font-weight:900; letter-spacing:0.6px; color:var(--text-main);">MARKET REGIME &amp; SENTIMENT</div>
            <div style="font-size:10px; color:var(--text-dim); font-family:var(--font-mono);">live gauges · ${regime.as_of_et || ''}</div>
          </div>
        </div>

        <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
          ${fg ? `<div style="display:flex; align-items:center; gap:9px; background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:7px 12px;">
            <div>
              <div style="font-size:9.5px; font-family:var(--font-mono); color:var(--text-muted); font-weight:700; letter-spacing:0.4px;">CNN FEAR &amp; GREED</div>
              <div style="font-size:20px; font-weight:900; font-family:var(--font-display); color:var(--text-main); line-height:1;">${fg.score ? fg.score.toFixed(0) : '–'}<span style="font-size:10px; color:var(--text-dim); font-weight:700;">/100</span></div>
              <div style="font-size:9.5px; font-weight:800; color:var(--text-muted);">${fg.rating || ''}</div>
            </div>
            ${gauge(fg.score || 0)}
          </div>` : ''}

          ${vix ? `<div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:7px 12px;">
            <div style="font-size:9.5px; font-family:var(--font-mono); color:var(--text-muted); font-weight:700; letter-spacing:0.4px;">VIX</div>
            <div style="font-size:18px; font-weight:900; font-family:var(--font-display); color:var(--text-main); line-height:1.1;">${vix.price !== null && vix.price !== undefined ? Number(vix.price).toFixed(2) : '–'}</div>
            <div style="font-size:9.5px; font-weight:700; max-width:190px; color:var(--text-muted);">${(vix.band || '').split('—')[0].trim() || 'n/a'}</div>
          </div>` : ''}

          ${tide ? `<div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:7px 12px;">
            <div style="font-size:9.5px; font-family:var(--font-mono); color:var(--text-muted); font-weight:700; letter-spacing:0.4px;">MARKET TIDE (SPY)</div>
            <div style="font-size:12.5px; font-weight:900; color:${tide.is_bullish ? 'var(--green)' : 'var(--rose-light)'};">${tide.trend || 'n/a'}</div>
            <div style="font-size:9.5px; font-family:var(--font-mono); color:var(--text-muted);">SPY ${tide.spy !== null && tide.spy !== undefined ? '$' + Number(tide.spy).toFixed(2) : '–'} · 20EMA ${tide.ema20 !== null && tide.ema20 !== undefined ? '$' + Number(tide.ema20).toFixed(2) : '–'} · 50SMA ${tide.sma50 !== null && tide.sma50 !== undefined ? '$' + Number(tide.sma50).toFixed(2) : '–'}</div>
            <div style="font-size:9.5px; font-family:var(--font-mono); color:var(--text-dim);">20d return ${tide.spy_20d_return !== null && tide.spy_20d_return !== undefined ? (Number(tide.spy_20d_return) >= 0 ? '+' : '') + Number(tide.spy_20d_return).toFixed(2) + '%' : 'n/a'}</div>
          </div>` : ''}

          ${breadth.universe ? `<div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:7px 12px;">
            <div style="font-size:9.5px; font-family:var(--font-mono); color:var(--text-muted); font-weight:700; letter-spacing:0.4px;">BREADTH (${breadth.universe})</div>
            <div style="font-size:12px; font-weight:800; font-family:var(--font-mono);"><span style="color:var(--green);">▲ ${breadth.advancing || 0}</span> <span style="color:var(--rose-light);">▼ ${breadth.declining || 0}</span> <span style="color:var(--text-dim);">▬ ${breadth.flat || 0}</span></div>
            <div style="height:5px; width:100%; min-width:96px; background:var(--bg-subtle); border-radius:3px; margin-top:5px; display:flex; overflow:hidden;">
              <div style="width:${((breadth.advancing || 0) / breadth.universe * 100).toFixed(1)}%; background:var(--green);"></div>
              <div style="width:${((breadth.flat || 0) / breadth.universe * 100).toFixed(1)}%; background:var(--text-dim);"></div>
              <div style="width:${((breadth.declining || 0) / breadth.universe * 100).toFixed(1)}%; background:var(--rose-light);"></div>
            </div>
          </div>` : ''}
        </div>
      </div>

      ${(drops.length || spikes.length) ? `
      <div style="margin-top:11px; padding-top:10px; border-top:1px solid var(--border); display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
        <div style="display:flex; align-items:center; gap:6px;">
          <span style="font-size:11px;">🌊</span>
          <span style="font-size:10px; font-weight:900; letter-spacing:0.6px; color:var(--text-muted);">DRAMATIC MOVERS<br><span style="font-size:8.5px; font-weight:700; color:var(--text-dim);">|Δ| ≥ 3% today · ⚡ ≥ 5%</span></span>
        </div>
        <div style="display:flex; gap:5px; flex-wrap:wrap; align-items:center;">
          ${drops.map(moverChip).join('')}
          <span style="color:var(--text-dim); font-size:10px;">│</span>
          ${spikes.map(moverChip).join('')}
        </div>
        <span style="font-size:9.5px; color:var(--text-dim); font-family:var(--font-mono); margin-left:auto;">${(movers.universe_size || 0)} scanned · click a chip to focus the chat</span>
      </div>` : ''}

      ${drastic.length ? `
      <div style="margin-top:9px; display:flex; gap:6px; flex-wrap:wrap; align-items:center;">
        <span style="font-size:9.5px; font-weight:900; color:var(--rose-light); letter-spacing:0.5px;">⚡ DRASTIC (≥5%):</span>
        ${drastic.map(d => `<span style="font-size:10px; font-family:var(--font-mono); padding:2px 7px; border-radius:4px; background:rgba(220,38,38,0.1); border:1px solid rgba(220,38,38,0.35); color:var(--rose-light);">${d.ticker || '?'} ${(d.chg_pct || 0) >= 0 ? '+' : ''}${d.chg_pct || 0}%${d.held ? ' · HELD' : ''}</span>`).join('')}
        <button class="btn secondary" style="font-size:9.5px; padding:2px 8px; margin-left:auto;" onclick="AppChat.askRevChat('Walk me through the drastic movers right now, why they moved, and whether any affect my holdings.')">💬 Explain the movers</button>
      </div>` : ''}
    </div>`;
  },

  toggleRowDrawer(drawerId, iconId) {
    const d = document.getElementById(drawerId);
    if (!d) return;
    const isHidden = (d.style.display === 'none');
    d.style.display = isHidden ? 'table-row' : 'none';
    const ic = document.getElementById(iconId);
    if (ic) ic.innerText = isHidden ? '▼' : '▶';
  },

  toggleBriefingTier2() {
    const c = document.getElementById('briefing-t2-container');
    const t = document.getElementById('briefing-t2-toggle');
    if (!c) return;
    const isHidden = (c.style.display === 'none' || !c.style.display);
    c.style.display = isHidden ? 'block' : 'none';
    if (t) t.innerText = isHidden ? '▼' : '▶';
  },

  async refreshBriefing(btn) {
    if (btn) {
      btn.disabled = true;
      btn.innerText = '🔄 Quoting...';
    }
    try {
      this._lastBriefingData = await window.AppApi.request('/api/desk/morning-briefing/refresh', { method: 'POST' });
      await this.loadToday();
    } catch (e) {
      alert('Failed refreshing morning briefing quotes: ' + e);
      if (btn) {
        btn.disabled = false;
        btn.innerText = '🔄 Refresh Live Quotes';
      }
    }
  },

  async setTastytradeAlert(ticker, btn) {
    if (btn) {
      btn.disabled = true;
      btn.innerText = '⏳ Setting...';
    }
    try {
      await window.AppApi.request('/api/tastytrade-alerts/sync-ticker', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ticker: ticker })
      });
      if (btn) {
        btn.innerText = '✅ TT Set';
        btn.style.borderColor = 'var(--green)';
        btn.style.color = 'var(--green)';
      }
    } catch (e) {
      alert('Failed setting Tastytrade cloud alert for ' + ticker + ': ' + e);
      if (btn) {
        btn.disabled = false;
        btn.innerText = '📲 TT Alerts';
      }
    }
  },

  renderInboxTable(items, prefix) {
    if (!items || items.length === 0) {
      return `<div style="padding:10px; color:var(--text-muted); font-size:11px; text-align:center;">No items.</div>`;
    }
    let out = `<table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px;">
      <thead>
        <tr style="background:var(--bg-surface); border-bottom:1px solid var(--border);">
          <th style="width:24px; padding:6px; text-align:center;"></th>
          <th style="padding:6px 8px; text-align:left;">Symbol</th>
          <th style="padding:6px 8px; text-align:left;">Setup</th>
          <th style="padding:6px 8px; text-align:center;">Decision</th>
          <th style="padding:6px 8px; text-align:center;">Deep Status</th>
          <th style="padding:6px 8px; text-align:right;">Action</th>
        </tr>
      </thead>
      <tbody>`;
    items.forEach((ib, idx) => {
      const sym = (ib.ticker || '').toUpperCase();
      const repDate = (ib.date && ib.date !== '–') ? ib.date.substring(0, 10) : 'latest';
      const dec = ib.llm_decision || '';
      const decTone = dec.includes('PASS') ? 'good' : dec.includes('WATCH') ? 'warn' : dec.includes('CUT') ? 'bad' : 'neutral';
      const rowId = `inbox-drawer-${prefix}-${idx}`;
      const iconId = `inbox-icon-${prefix}-${idx}`;
      out += `
        <tr style="border-bottom:1px solid var(--border); cursor:pointer;" onclick="AppDesk.toggleRowDrawer('${rowId}', '${iconId}')">
          <td style="padding:6px; text-align:center; color:var(--text-muted); font-size:10px;"><span id="${iconId}">▶</span></td>
          <td style="padding:6px 8px; font-weight:700; color:var(--cyan);"><a href="javascript:void(0)" class="tv-symbol-hover" data-ticker="${sym}" title="$${sym} · Click for modal · Ctrl/Cmd+Click for new tab · Hover for Live Chart" onclick="if(window.AppSwing){ AppSwing.handleTickerClick(event, '${sym}', '${repDate}', 'local'); }">${sym}</a></td>
          <td style="padding:6px 8px;">${this.fmt(ib.setup)}${this.setupTagChip(ib)}</td>
          <td style="padding:6px 8px; text-align:center;">${this.pill(dec || '–', decTone)}</td>
          <td style="padding:6px 8px; text-align:center;">${this.pill((ib.deep_status || 'none').toUpperCase(), ib.deep_status === 'COMPLETED' ? 'good' : ib.deep_status === 'RUNNING' ? 'info' : 'neutral')}</td>
          <td style="padding:6px 8px; text-align:right;">
            <button class="btn secondary" style="font-size:10px; padding:2px 8px;" onclick="event.stopPropagation(); AppDesk.triggerDeep('${sym}', this)">🔬 Run deep</button>
          </td>
        </tr>
        <tr id="${rowId}" style="display:none; background:var(--bg-main);">
          <td colspan="6" style="padding:10px 14px; border-bottom:1px solid var(--border);">
            <div style="display:flex; flex-direction:column; gap:6px;">
              <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
                <div style="font-size:11px; font-weight:700; color:var(--text-muted);">
                  SETUP: <span style="color:var(--text-main);">${this.fmt(ib.setup)}</span> · 
                  GATE: <span style="color:var(--text-main);">${this.fmt(ib.gate_status, 'PENDING')}</span>
                </div>
                <div style="display:flex; gap:6px;">
                  <button class="btn secondary" style="font-size:10px; padding:3px 8px;" onclick="AppSwing.openReportModal('${repDate}', '${sym}', 'local')">📑 Open Local Dossier</button>
                  <button class="btn secondary" style="font-size:10px; padding:3px 8px;" onclick="AppDesk.triggerDeep('${sym}', this)">🔬 Dispatch Deep</button>
                </div>
              </div>
              ${ib.llm_playbook ? `<div style="font-size:11px; color:var(--text-main); background:var(--bg-surface); padding:8px 10px; border-radius:6px; border:1px solid var(--border); line-height:1.4;"><b>Playbook / Thesis:</b> ${ib.llm_playbook}</div>` : ''}
            </div>
          </td>
        </tr>
      `;
    });
    out += `</tbody></table>`;
    return out;
  },

  fmt(v, d) {
    d = d || '–';
    return (v === null || v === undefined || v === '') ? d : v;
  },

  // PB funnel chip. 'unmeasured' is rendered as a dash, never as a green check.
  pbChip(bucket) {
    if (!bucket || bucket === 'unmeasured' || bucket === 'pre-PB') return '';
    const isPb = bucket === 'PB';
    const tone = isPb ? 'var(--green)' : 'var(--text-muted)';
    const label = isPb ? 'PB' : 'no PB';
    return `<span title="${isPb ? 'PB funnel set: the measured long-side gate' : 'PB funnel clear: a measured exclusion'}"
                 style="margin-left:4px; font-size:9.5px; font-weight:800; color:${tone};">${label}</span>`;
  },

  // TradingView setup name -> measured lane. A+ Trend Long and Early Action Long are the two
  // biggest families in the inbox (41 and 27 rows) and neither has ever been measured, so they
  // are tagged rather than left to read like a tradable setup.
  setupTagChip(ib) {
    const tag = ib.setup_tag;
    if (!tag) return '';
    const tone = {
      measured: 'var(--green)',
      'no edge': 'var(--rose-light)',
      'negative ev': 'var(--rose-light)',
      'chase risk': 'var(--rose-light)',
      excluded: 'var(--rose-light)',
      'hard cut': 'var(--rose-light)',
      unmeasured: 'var(--text-muted)',
      'awaiting scrape': 'var(--cyan)',
      'watch only': 'var(--amber)'
    }[tag] || 'var(--text-muted)';

    let tip = tag;
    if (tag === 'chase risk') tip = 'A+ Trend Long measured -0.18R vs same-day tape across n=739 emails. Chase risk, not a buy cue.';
    if (tag === 'no edge') tip = 'Early Action maps to ACTION (code 2), measured -0.11R vs same-day tape across n=521 emails. Not an edge.';
    if (tag === 'negative ev') tip = 'COIL crossed n=403 forward observations at -0.31R mean (PF 0.40, MEASURED_NEGATIVE; -0.12R vs tape on Coiled VCP emails).';
    if (tag === 'awaiting scrape') tip = 'Stage-1 discovery row awaiting TradingView Data Window scrape & local triage; upgrades to its real lane once scraped.';
    if (tag === 'unmeasured') tip = 'Fewer than 200 scored observations for this alert family. Treat as discovery levels only.';
    if (tag === 'measured' && ib.setup_prior_win) {
      tip = `Measured: ${parseFloat(ib.setup_prior_win).toFixed(0)}% win / ${parseFloat(ib.setup_prior_ev) >= 0 ? '+' : ''}${parseFloat(ib.setup_prior_ev).toFixed(2)}R`;
    }
    const prior = (tag === 'measured' && ib.setup_prior_win)
      ? ` <span style="color:var(--text-muted);">${parseFloat(ib.setup_prior_win).toFixed(0)}% / ${parseFloat(ib.setup_prior_ev) >= 0 ? '+' : ''}${parseFloat(ib.setup_prior_ev).toFixed(2)}R</span>`
      : '';
    return `<span title="${tip}" style="display:block; font-size:9.5px; font-weight:800; color:${tone}; margin-top:2px;">${tag.toUpperCase()}${prior}</span>`;
  },

  // Stop width in ATR. Under 0.7 ATR the stop sits inside daily noise, so any R:R computed from
  // it is an artifact -- the corpus median is 0.69 ATR and 65% of stops get hit.
  stopAtrCell(r) {
    const v = r.stop_width_atr;
    if (v === null || v === undefined || v === '') {
      return `<span style="color:var(--text-muted);" title="No ATR at signal, so the stop width cannot be measured.">–</span>`;
    }
    const tight = parseFloat(v) < 0.7;
    return `<span style="font-family:var(--font-mono); font-weight:${tight ? 800 : 600};
                   color:${tight ? 'var(--amber)' : 'var(--text-main)'};"
                   title="${tight ? 'Stop is inside daily noise (&lt;0.7 ATR). The R:R on this row is an artifact of the denominator, not an edge.' : 'Stop distance in ATR'}">
              ${parseFloat(v).toFixed(2)}${tight ? ' ⚠️' : ''}</span>`;
  },

  // The measured base rate for the row's lane, so the ticker is read against it.
  lanePriorCell(r) {
    if (r.lane_prior_win === null || r.lane_prior_win === undefined) {
      return `<span style="color:var(--text-muted);">no prior</span>`;
    }
    const win = parseFloat(r.lane_prior_win);
    const ev = parseFloat(r.lane_prior_ev);
    const tone = ev > 0.05 ? 'var(--green)' : (ev < 0 ? 'var(--rose-light)' : 'var(--text-muted)');
    return `<span style="color:${tone}; font-weight:600;"
                  title="Measured win rate and expectancy for the ${r.lane || ''} lane${r.pb_bucket === 'PB' ? ' with the PB funnel set' : ''}.">
              ${win.toFixed(0)}% / ${(ev >= 0 ? '+' : '') + ev.toFixed(2)}R</span>`;
  },

  // R:R gate control. Sits on the KPI strip because it decides what "needs you" contains, and it
  // shows the measured lane prior next to the number so the bar is tuned against the base rate
  // rather than against a hunch. Preset buttons, bounds, and defaults all come from the server --
  // nothing about the gates is hardcoded here.
  rrGateControl(todayData) {
    const gates = (todayData && todayData.rr_gates) ? todayData.rr_gates : null;
    if (!gates || !gates.values) return '';

    const v = gates.values, b = gates.bounds || {}, ov = gates.overridden || {}, hints = gates.hints || {};
    const presets = gates.presets || [];

    const presetRow = presets.length ? `
      <div style="display:flex; gap:4px; align-items:center; margin-left:2px;">
        ${presets.map(p => `
          <button class="btn secondary"
                  style="font-size:11px; font-weight:800; padding:3px 8px; font-family:var(--font-mono);
                         ${p.active ? 'border-color:var(--amber); color:var(--amber); background:rgba(251,191,36,0.12); font-weight:900;' : ''}"
                  title="${p.blurb}"
                  onclick="AppDesk.applyRRPreset('${p.name}')">${p.label}</button>`).join('')}
      </div>` : '';

    const input = (key) => {
      const bd = b[key] || { min: 0, max: 100 };
      const isOver = ov[key];
      return `<label style="display:flex; flex-direction:column; gap:2px; font-size:10px;
                     font-weight:700; color:var(--text-muted); letter-spacing:0.3px;">
          <span>${(gates.labels && gates.labels[key]) || key.toUpperCase()}</span>
          <input id="rr-${key}" type="number" step="0.1" min="${bd.min}" max="${bd.max}"
                 value="${v[key]}"
                 title="${hints[key] || ''}"
                 style="width:88px; padding:3px 6px; font-size:12px; font-weight:700;
                        font-family:var(--font-mono); border-radius:5px;
                        border:1px solid ${isOver ? 'var(--amber)' : 'var(--border)'};
                        background:var(--bg-input, var(--bg-main)); color:var(--text-main);" />
          ${isOver ? `<span style="font-size:9px; color:var(--amber);">changed from ${gates.defaults[key]}</span>` : ''}
        </label>`;
    };

    return `<div style="display:flex; align-items:center; gap:10px; padding:8px 12px;
                          border:1px dashed var(--border); border-radius:10px;
                          background:var(--bg-subtle); flex-wrap:wrap;">
      <div style="display:flex; flex-direction:column; gap:2px;">
        <div style="font-size:10px; font-weight:800; letter-spacing:0.5px; color:var(--text-muted);">R:R GATES</div>
        <div style="font-size:9.5px; color:var(--text-muted); font-weight:600; max-width:210px; line-height:1.3;">
          Moves the needs-you queue and the ENTRY push gate. It does not loosen the stop-ATR floor
          or the PB requirement.</div>
      </div>
      ${presetRow}
      ${input('rr_market_min')}
      ${input('rr_hi_rr')}
      <div style="display:flex; flex-direction:column; gap:4px;">
        <button class="btn secondary" style="font-size:10.5px; padding:3px 10px;"
                title="Apply, then reload the desk"
                onclick="AppDesk.saveRRConfig()">Save</button>
        <button class="btn secondary" style="font-size:10.5px; padding:3px 10px;"
                title="Restore the measured defaults"
                onclick="AppDesk.resetRRConfig()">Reset</button>
      </div>
      <div id="rr-config-status" style="font-size:10px; font-weight:700; color:var(--text-muted);"></div>
    </div>`;
  },

  async applyRRPreset(name) {
    const status = document.getElementById('rr-config-status');
    if (status) { status.textContent = 'applying…'; status.style.color = 'var(--text-muted)'; }
    try {
      const res = await fetch(`/api/desk/rr-config/preset/${encodeURIComponent(name)}`, { method: 'POST' });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
      if (status) { status.textContent = `${body.active_preset || name} applied`; status.style.color = 'var(--green)'; }
      this.loadToday();
    } catch (e) {
      if (status) { status.textContent = e.message; status.style.color = 'var(--rose-light)'; }
    }
  },

  async saveRRConfig() {
    const status = document.getElementById('rr-config-status');
    const payload = {};
    for (const key of ['rr_market_min', 'rr_hi_rr']) {
      const el = document.getElementById(`rr-${key}`);
      if (!el) continue;
      const parsed = parseFloat(el.value);
      // parseFloat('') is NaN, which JSON.stringify turns into null, which the route drops as
      // "leave alone" -- so a cleared box silently no-ops while still reporting 'saved'.
      if (Number.isFinite(parsed)) payload[key] = parsed;
      else {
        if (status) {
          status.textContent = `${key} is not a number`;
          status.style.color = 'var(--rose-light)';
        }
        return;
      }
    }
    if (!Object.keys(payload).length) return;

    if (status) { status.textContent = 'saving…'; status.style.color = 'var(--text-muted)'; }
    try {
      await fetch('/api/desk/rr-config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }).then(async (res) => {
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
        return body;
      });
      if (status) { status.textContent = 'saved'; status.style.color = 'var(--green)'; }
      this.loadToday();
    } catch (e) {
      if (status) { status.textContent = e.message; status.style.color = 'var(--rose-light)'; }
    }
  },

  async resetRRConfig() {
    const status = document.getElementById('rr-config-status');
    if (status) { status.textContent = 'resetting…'; status.style.color = 'var(--text-muted)'; }
    try {
      const res = await fetch('/api/desk/rr-config/reset', { method: 'POST' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      if (status) { status.textContent = 'reset'; status.style.color = 'var(--green)'; }
      this.loadToday();
    } catch (e) {
      if (status) { status.textContent = e.message; status.style.color = 'var(--rose-light)'; }
    }
  },

  pill(text, tone) {
    tone = tone || 'neutral';
    const colors = {
      neutral: 'var(--text-muted)',
      info: 'var(--cyan)',
      warn: 'var(--amber)',
      bad: 'var(--rose-light)',
      good: 'var(--green)'
    };
    return `<span class="badge" style="border-color:${colors[tone]}; color:${colors[tone]};">${text}</span>`;
  },

  kpi(label, value, sub, tone) {
    tone = tone || 'neutral';
    const colors = {
      neutral: 'var(--text-main)',
      info: 'var(--cyan)',
      warn: 'var(--amber)',
      bad: 'var(--rose-light)',
      good: 'var(--green)'
    };
    return `<div style="background:var(--bg-surface); padding:10px 14px; border-radius:8px; border:1px solid var(--border); flex:1; min-width:100px; text-align:center;">
      <div style="font-size:10px; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.5px; font-weight:700;">${label}</div>
      <div style="font-size:18px; font-weight:800; color:${colors[tone]}; font-family:var(--font-mono); margin-top:2px;">${value}</div>
      <div style="font-size:10px; color:var(--text-muted); margin-top:2px;">${sub || ''}</div>
    </div>`;
  },

  _todaySubTab: 'opps',
  _oppsFilter: 'ALL',
  _lastTodayData: null,
  _lastCoverageData: null,
  _lastMissedMovesData: null,
  _lastBriefingData: null,
  _lastFeedbackData: null,
  _isPollingToday: false,
  _pollingStartedAt: 0,

  renderSkeleton() {
    return `
      <div style="display:flex; flex-direction:column; gap:16px;">
        <div class="station-card" style="padding:16px 20px; border-left:4px solid var(--cyan-glow); min-height:76px; display:flex; align-items:center; justify-content:space-between; animation:pulse 1.5s infinite ease-in-out;">
          <div style="display:flex; align-items:center; gap:12px;">
            <div style="width:28px; height:28px; background:var(--bg-subtle); border-radius:6px;"></div>
            <div>
              <div style="width:220px; height:16px; background:var(--bg-subtle); border-radius:4px; margin-bottom:6px;"></div>
              <div style="width:320px; height:12px; background:var(--bg-subtle); border-radius:4px;"></div>
            </div>
          </div>
          <div style="width:160px; height:28px; background:var(--bg-subtle); border-radius:6px;"></div>
        </div>
        <div class="station-card" style="padding:20px; min-height:220px; animation:pulse 1.5s infinite ease-in-out;">
          <div style="display:flex; justify-content:space-between; margin-bottom:16px;">
            <div style="width:240px; height:18px; background:var(--bg-subtle); border-radius:4px;"></div>
            <div style="width:120px; height:18px; background:var(--bg-subtle); border-radius:4px;"></div>
          </div>
          <div style="display:grid; grid-template-columns:repeat(auto-fill, minmax(320px, 1fr)); gap:12px;">
            <div style="height:110px; background:var(--bg-subtle); border-radius:8px;"></div>
            <div style="height:110px; background:var(--bg-subtle); border-radius:8px;"></div>
            <div style="height:110px; background:var(--bg-subtle); border-radius:8px;"></div>
          </div>
        </div>
      </div>
    `;
  },

  // Feedback fields the user has typed into. The full re-render replaces the whole sub-tab
  // subtree, so their values are captured before the swap and put back after it; a controller
  // reload (deep-research dispatch, position action, sub-tab switch) must not eat an unsaved note.
  _dirtyFeedbackIds: new Set(),
  _feedbackGuardBound: false,

  /** Null holes and non-objects out of a feed array. Same rule as renderRegimeStrip's _clean. */
  _list(a) {
    return Array.isArray(a) ? a.filter(r => r && typeof r === 'object') : [];
  },

  _phaseTone(pulse) {
    const p = pulse || {};
    return p.market_open ? 'green' : (p.market_phase === 'AFTER_HOURS' || p.market_phase === 'PRE_MARKET') ? 'amber' : 'red';
  },

  _setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.innerText = String(text);
  },

  // The one screen that answers "what do I do today": act now, accumulate, or wait.
  // Rendered right under the bat signal so nothing requires scrolling a research page.
  renderExecutiveBrief(brief) {
    if (!brief || typeof brief !== 'object') return '';
    const bucket = (title, tone, rawRows, fmt) => {
      const rows = this._list(rawRows);
      return !rows.length ? '' : `
      <div style="flex:1; min-width:240px; background:var(--bg-main); border:1px solid ${tone.border}; border-radius:10px; padding:9px 11px;">
        <div style="font-size:9.5px; font-weight:900; letter-spacing:0.5px; color:${tone.fg}; text-transform:uppercase; margin-bottom:5px;">${title}</div>
        ${rows.map(r => `<div style="display:flex; align-items:center; gap:6px; font-size:10.5px; font-family:var(--font-mono); margin-bottom:3px;">
          <b style="color:var(--cyan-glow); min-width:44px;">${r.ticker || '–'}</b>
          <span style="color:var(--text-main);">${fmt(r)}</span>
          ${r.date ? `<span style="color:var(--text-dim); font-size:9px;" title="plan date">${String(r.date).slice(5)}</span>` : ''}
          <button class="btn secondary" style="margin-left:auto; padding:0 5px; font-size:9.5px; font-weight:700; color:var(--blue);"
                  onclick="if(window.AppChat) AppChat.openChatWithPrompt(${r.held ? `'Evaluate my held $${r.ticker} position and standalone plan (spot $${r.spot}${(r.zone && r.zone[1] > 0) ? `, pullback zone $${r.zone[0]}-$${r.zone[1]}` : ''}, stop $${r.stop}): hold core / add on pullback, or monetize via covered call / collar?'` : `'Evaluate $${r.ticker} against its plan (spot $${r.spot}${(r.zone && r.zone[1] > 0) ? `, zone $${r.zone[0]}-$${r.zone[1]}` : ''}, stop $${r.stop}): enter now, wait for pullback, or take the defined-risk option?'`}, '${r.ticker}')">💬</button>
        </div>`).join('')}
      </div>`;
    };
    const body = [
      bucket('🎯 1-4W Swings (Act Now)', { fg: '#10b981', border: 'rgba(16,185,129,0.45)' }, brief.act_now,
             r => `$${r.spot}${r.vehicle && r.vehicle !== 'SHARES' ? ' · ' + r.vehicle : ''}${r.rr ? ' · R:R ' + r.rr : ''}`),
      bucket('🏛️ Long-Term Compounders (In Zone)', { fg: '#38bdf8', border: 'rgba(56,189,248,0.45)' }, brief.compounders,
             r => `$${r.spot}${r.in_zone ? ' · IN ZONE' : ' · wait ' + (r.zone && r.zone[1] ? '$' + r.zone[1] : '')}${r.leaps_time_value_pct ? ' · LEAPS TV ' + r.leaps_time_value_pct + '%' : ''}`),
      bucket('🎣 Bottom-Fish Franchises (-20%+)', { fg: '#a855f7', border: 'rgba(168,85,247,0.45)' }, brief.bottom_fish,
             r => `$${r.spot} (${r.dd_52w_pct}%) · CSP / >20SMA`),
      bucket('⚡ Quick Trades (0DTE-5d Rent Only)', { fg: '#f59e0b', border: 'rgba(245,158,11,0.45)' },
             brief.quick_trades,
             r => `$${r.spot} · ${r.vehicle || 'wait >20SMA'}`),
      bucket('⏳ Wait (Stage-4 Tape)', { fg: '#94a3b8', border: 'rgba(148,163,184,0.45)' }, brief.shopping_list,
             r => `$${r.spot} · wait >20EMA`),
    ].join('');
    if (!body) return '';
    return `
      <div style="border:1px solid var(--border); border-radius:10px; padding:9px 11px; background:var(--bg-subtle);">
        <div style="display:flex; align-items:center; gap:8px; margin-bottom:7px; flex-wrap:wrap;">
          <span style="font-size:10px; font-weight:900; letter-spacing:0.5px; color:var(--text-muted);">📋 EXECUTIVE RESEARCH BRIEF</span>
          <span style="font-size:9px; color:var(--text-dim);">${brief.as_of || ''}</span>
          <div style="margin-left:auto; display:inline-flex; gap:5px; align-items:center; flex-wrap:wrap;">
            ${['QQQ','SPY','SMH','IWM','SPX'].map(s => `<button class="btn secondary" style="font-size:9.5px; padding:2px 7px; font-weight:800;" onclick="AppDesk.loadExhaustionPlaybook('${s}')">📉 ${s} Bounce</button>`).join('')}
            <button class="btn secondary" style="font-size:9.5px; padding:2px 8px; font-weight:700;"
                    onclick="fetch('/api/desk/executive-brief/push', {method:'POST'}).then(r=>r.json()).then(x=>alert(x.pushed ? 'Pushed to phone + bell' : (x.reason || 'Nothing to push')))">📲 Push to phone</button>
          </div>
        </div>
        <div id="desk-exhaustion-drawer"></div>
        <div style="display:flex; gap:9px; flex-wrap:wrap;">${body}</div>
      </div>`;
  },

  _renderExecutiveBrief(brief) {
    this._writeMemo('desk-exec-brief', 'exec_brief', brief || null, (b) => this.renderExecutiveBrief(b));
  },

  renderMorningBriefing(briefingData) {
    const b = briefingData || {};
    const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const fPx = (v) => (v !== null && v !== undefined && isFinite(Number(v)) && Number(v) > 0) ? `$${Number(v).toFixed(2)}` : '–';
    const t1 = this._list(b.tier1_actionable);
    const t2 = this._list(b.tier2_stalking);
    const t3Count = Number(b.tier3_count || (Array.isArray(b.tier3_monitor) ? b.tier3_monitor.length : 0));
    const total = Number(b.total_researched || (t1.length + t2.length + t3Count));
    const genTime = b.generated_at ? new Date(b.generated_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '–';
    const t2Open = t1.length === 0 && t2.length > 0;

    const t1Html = t1.length === 0
      ? `<div style="padding:14px 16px; text-align:center; color:var(--text-muted); font-size:12px; background:var(--bg-main); border:1px solid var(--border); border-radius:8px;">No Tier-1 setups inside immediate entry zone right now. Review Tier-2 coiled stalking limits below.</div>`
      : `<div style="display:grid; grid-template-columns:repeat(auto-fill, minmax(340px, 1fr)); gap:12px;">
          ${t1.map(s => {
            const sym = esc(s.ticker || '–');
            const repDate = esc(s.report_date || 'latest');
            const dist = s.dist_pct != null && isFinite(Number(s.dist_pct)) ? Number(s.dist_pct) : null;
            const distTxt = s.in_zone ? 'IN ZONE' : (dist != null ? `${dist > 0 ? '+' : ''}${dist.toFixed(2)}%` : '–');
            const distCol = s.in_zone ? 'var(--green)' : (dist != null && Math.abs(dist) <= 1.5 ? 'var(--cyan)' : 'var(--amber)');
            const rrTxt = Number(s.live_rr) > 0 ? `R:R ${Number(s.live_rr).toFixed(2)}:1` : '–';
            const bullets = Array.isArray(s.pm_bullets) ? s.pm_bullets.filter(Boolean) : [];
            return `
              <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:10px; padding:14px; display:flex; flex-direction:column; justify-content:space-between; gap:10px;">
                <div>
                  <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                    <div>
                      <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                        <span style="font-size:17px; font-weight:900; color:var(--cyan); font-family:var(--font-mono); cursor:pointer;" onclick="if(window.AppSwing) AppSwing.openReportModal('${repDate}', '${sym}', 'plan', event)">${sym}</span>
                        <span class="pill ${s.side === 'SHORT' ? 'red' : 'green'}" style="font-size:9.5px; font-weight:800;">${esc(s.side || 'LONG')}</span>
                        <span class="pill cyan" style="font-size:9.5px; font-weight:800;">${esc(String(s.state || 'IN_ZONE').replace(/_/g, ' '))}</span>
                      </div>
                      <div style="font-size:10.5px; color:var(--text-muted); margin-top:3px;">${esc(s.vintage || repDate)} &middot; Score <b>${esc(s.score ?? '–')}</b>/100 &middot; Conv ${esc(s.conviction ?? '–')}/10</div>
                    </div>
                    <div style="text-align:right; font-family:var(--font-mono);">
                      <div style="font-size:15px; font-weight:800; color:var(--text-main);">${fPx(s.spot_price)}</div>
                      <div style="font-size:11px; font-weight:700; color:${distCol};">${distTxt}</div>
                    </div>
                  </div>
                  <div style="margin-top:8px; background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:8px 10px; font-size:11px; font-family:var(--font-mono);">
                    <div style="font-weight:700; color:var(--text-main);">${esc(s.vehicle_label || 'EQUITY SHARES')}</div>
                    <div style="display:flex; gap:10px; flex-wrap:wrap; margin-top:4px; font-size:10.5px; color:var(--text-muted);">
                      <span>Zone: ${fPx(s.entry_low)}&ndash;${fPx(s.entry_high)}</span>
                      <span>Stop: <b style="color:var(--rose-light);">${fPx(s.tactical_stop)}</b></span>
                      <span>T1: <b style="color:var(--green);">${fPx(s.target_1)}</b></span>
                      <span style="color:var(--green); font-weight:700;">${rrTxt}</span>
                    </div>
                  </div>
                  ${bullets.length ? `<div style="margin-top:8px; font-size:11px; color:var(--text-main); line-height:1.45; background:var(--bg-surface); border-radius:6px; padding:8px 10px; border:1px solid var(--border);">${bullets.map(x => `<div style="margin-bottom:3px;">&bull; ${x}</div>`).join('')}</div>` : ''}
                  ${s.gate_warning ? `<div style="margin-top:4px; font-size:10.5px; color:var(--amber); font-family:var(--font-mono);">${esc(s.gate_warning)}</div>` : ''}
                </div>
                <div style="display:flex; gap:6px; flex-wrap:wrap;">
                  <button class="btn secondary" style="flex:1; font-size:11px; padding:4px 8px; font-weight:700; color:var(--cyan);" onclick="if(window.AppSwing) AppSwing.openReportModal('${repDate}', '${sym}', 'plan', event)">Dossier</button>
                  <button class="btn secondary" style="flex:1; font-size:11px; padding:4px 8px;" onclick="AppDesk.setTastytradeAlert('${sym}', this)">TT Alerts</button>
                </div>
              </div>`;
          }).join('')}
        </div>`;

    const t2Html = t2.length === 0 ? '' : `
      <div style="margin-top:16px; border-top:1px solid var(--border); padding-top:12px;">
        <div style="display:flex; justify-content:space-between; align-items:center; cursor:pointer; gap:8px; flex-wrap:wrap;" onclick="AppDesk.toggleBriefingTier2()">
          <div style="font-size:12.5px; font-weight:800; color:var(--amber);">
            <span id="briefing-t2-toggle">${t2Open ? '&#9660;' : '&#9654;'}</span> TIER 2: COILED STALKING SETUPS (${t2.length})
            <span style="font-size:11px; font-weight:500; color:var(--text-muted); margin-left:6px;">Resting limits waiting for price to reach entry zone</span>
          </div>
          <span style="font-size:11px; color:var(--cyan); font-weight:700;">Toggle list</span>
        </div>
        <div id="briefing-t2-container" style="display:${t2Open ? 'block' : 'none'}; margin-top:10px; overflow-x:auto;">
          <table class="data-table" style="width:100%; border-collapse:collapse; font-size:11.5px; min-width:760px;">
            <thead>
              <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border);">
                <th style="padding:7px 10px; text-align:left;">Ticker</th>
                <th style="padding:7px 10px; text-align:left;">Side</th>
                <th style="padding:7px 10px; text-align:left;">Vintage</th>
                <th style="padding:7px 10px; text-align:right;">Spot</th>
                <th style="padding:7px 10px; text-align:right;">Dist %</th>
                <th style="padding:7px 10px; text-align:right;">Live R:R</th>
                <th style="padding:7px 10px; text-align:left;">Vehicle &amp; Plan</th>
                <th style="padding:7px 10px; text-align:center;">Score</th>
                <th style="padding:7px 10px; text-align:right;">Action</th>
              </tr>
            </thead>
            <tbody>
              ${t2.map(s => {
                const sym = esc(s.ticker || '–');
                const repDate = esc(s.report_date || 'latest');
                const dist = s.dist_pct != null && isFinite(Number(s.dist_pct)) ? Number(s.dist_pct) : null;
                const rr = Number(s.live_rr) > 0 ? `${Number(s.live_rr).toFixed(2)}:1` : '–';
                return `
                  <tr style="border-bottom:1px solid var(--border);">
                    <td style="padding:7px 10px; font-weight:800; color:var(--cyan); font-family:var(--font-mono); cursor:pointer;" onclick="if(window.AppSwing) AppSwing.openReportModal('${repDate}', '${sym}', 'plan', event)">${sym}</td>
                    <td style="padding:7px 10px;"><span class="pill ${s.side === 'SHORT' ? 'red' : 'green'}" style="font-size:9.5px; font-weight:800;">${esc(s.side || 'LONG')}</span></td>
                    <td style="padding:7px 10px; color:var(--text-muted); font-size:10.5px;">${esc(s.vintage || repDate)}</td>
                    <td style="padding:7px 10px; text-align:right; font-family:var(--font-mono); font-weight:700;">${fPx(s.spot_price)}</td>
                    <td style="padding:7px 10px; text-align:right; font-family:var(--font-mono); color:var(--amber); font-weight:700;">${dist != null ? `${dist > 0 ? '+' : ''}${dist.toFixed(2)}%` : '–'}</td>
                    <td style="padding:7px 10px; text-align:right; font-family:var(--font-mono);">${rr}</td>
                    <td style="padding:7px 10px; font-family:var(--font-mono); font-size:11px;">${esc(s.vehicle_label || '–')}</td>
                    <td style="padding:7px 10px; text-align:center; font-family:var(--font-mono); font-weight:700;">${esc(s.score ?? '–')}</td>
                    <td style="padding:7px 10px; text-align:right; white-space:nowrap;">
                      <button class="btn secondary" style="font-size:10px; padding:2px 8px;" onclick="if(window.AppSwing) AppSwing.openReportModal('${repDate}', '${sym}', 'plan', event)">Dossier</button>
                      <button class="btn secondary" style="font-size:10px; padding:2px 8px;" onclick="AppDesk.setTastytradeAlert('${sym}', this)">TT Alert</button>
                    </td>
                  </tr>`;
              }).join('')}
            </tbody>
          </table>
        </div>
      </div>`;

    return `
      <div class="station-card" style="border-left:4px solid var(--cyan-glow); padding:18px 20px;">
        <div style="display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:12px; margin-bottom:14px;">
          <div>
            <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
              <span style="font-size:15px; font-weight:900; letter-spacing:0.5px; color:var(--text-main);">MORNING EXECUTIVE BRIEFING</span>
              ${b.briefing_date ? `<span class="pill cyan" style="font-size:10px; font-weight:800; font-family:var(--font-mono);">${esc(b.briefing_date)}</span>` : ''}
              <span class="pill" style="font-size:10px; font-weight:700;">${total} Researched &middot; ${t1.length} Tier-1 &middot; ${t2.length} Stalking &middot; ${t3Count} Monitor</span>
            </div>
            <div style="font-size:11.5px; color:var(--text-muted); margin-top:4px;">
              ${esc(b.summary_headline || 'Rolling 7-day deep research setups scored against live quotes.')}
            </div>
          </div>
          <div style="display:flex; align-items:center; gap:8px;">
            <span style="font-size:11px; font-family:var(--font-mono); color:var(--text-muted);">Updated: ${esc(genTime)}</span>
            <button class="btn secondary" style="font-size:11px; padding:4px 10px; font-weight:700;" onclick="AppDesk.refreshBriefing(this)">Refresh Live Quotes</button>
          </div>
        </div>
        <div style="font-size:12px; font-weight:800; color:var(--green); letter-spacing:0.4px; text-transform:uppercase; margin-bottom:8px;">
          TIER 1: ACTIONABLE OPPORTUNITIES (${t1.length})
        </div>
        ${t1Html}
        ${t2Html}
      </div>`;
  },

  async loadExhaustionPlaybook(ticker = 'QQQ', targetUsd = null) {
    const host = document.getElementById('desk-exhaustion-drawer');
    if (!host) return;
    host.innerHTML = `<div style="padding:8px 10px; margin-bottom:8px; border:1px solid var(--border); border-radius:8px; font-size:11px; color:var(--text-muted);">⏳ Computing ${ticker} selling-exhaustion, 20y analogs &amp; 1R option stress test...</div>`;
    try {
      const qTgt = (targetUsd && Number(targetUsd) > 0) ? `&target_profit=${Number(targetUsd)}` : '';
      const r = await fetch(`/api/desk/exhaustion-playbook?ticker=${encodeURIComponent(ticker)}${qTgt}`);
      const d = r.ok ? await r.json() : null;
      if (!d || !d.success) { host.innerHTML = ''; return; }
      const ex = d.exhaustion || {};
      const an = (d.analogs_20y && d.analogs_20y.horizons) || {};
      const vCol = ex.verdict === 'EXHAUSTION_CONFIRMED' ? '#10b981' : (ex.verdict.startsWith('WAIT') ? '#f43f5e' : '#f59e0b');
      const hzLine = ['1d','5d','21d','252d'].filter(k => an[k]).map(k =>
        `<b>${k}:</b> ${an[k].win_pct}% win (med ${an[k].median_pct >= 0 ? '+' : ''}${an[k].median_pct}%)`
      ).join(' · ');
      const stRows = (d.structures || []).map(s => {
        const hi = s.tag === 'SWEET_SPOT_TIME_AND_DELTA';
        return `<tr style="${hi ? 'background:rgba(16,185,129,0.09); font-weight:700;' : ''}">
          <td style="padding:4px 7px;">${s.label} ${hi ? '⭐' : ''}</td>
          <td style="padding:4px 7px; text-align:right;">$${s.cost_usd}</td>
          <td style="padding:4px 7px; text-align:right;">-$${Math.abs(s.theta_per_day_usd)}/d</td>
          <td style="padding:4px 7px; text-align:right;">+${s.pts_for_target ?? '?'}pt (${s.pct_move_for_target ?? '?'}%)</td>
          <td style="padding:4px 7px; text-align:right; color:${s.pnl_on_2pct_bounce_usd >= 0 ? '#10b981' : '#f43f5e'};">${s.pnl_on_2pct_bounce_usd >= 0 ? '+' : ''}$${s.pnl_on_2pct_bounce_usd}</td>
          <td style="padding:4px 7px; text-align:right; color:${s.pnl_after_dip_and_day25_recover_usd >= 0 ? '#10b981' : '#f43f5e'};">${s.pnl_after_dip_and_day25_recover_usd >= 0 ? '+' : ''}$${s.pnl_after_dip_and_day25_recover_usd}</td>
        </tr>`;
      }).join('');
      host.innerHTML = `<div style="padding:10px 12px; margin-bottom:8px; border:1px solid ${vCol}; border-radius:8px; background:var(--bg-main); font-size:11px; font-family:var(--font-mono);">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:5px;">
          <div><b style="font-size:12.5px; color:var(--cyan-glow);">${d.ticker} $${d.spot}</b> (${ex.ret_2d_pct >= 0 ? '+' : ''}${ex.ret_2d_pct}% 2d) · <b style="color:${vCol};">${ex.verdict}</b></div>
          <div style="display:flex; gap:5px; align-items:center;">
            <input id="exh-sym-in" value="${d.ticker}" style="width:58px; padding:2px 5px; font-size:10.5px; background:var(--bg-surface); color:var(--text-main); border:1px solid var(--border); border-radius:4px;" />
            <input id="exh-tgt-in" type="number" value="${d.target_profit_usd}" style="width:62px; padding:2px 5px; font-size:10.5px; background:var(--bg-surface); color:var(--text-main); border:1px solid var(--border); border-radius:4px;" />
            <button class="btn secondary" style="padding:2px 7px; font-size:10px;" onclick="AppDesk.loadExhaustionPlaybook(document.getElementById('exh-sym-in').value, document.getElementById('exh-tgt-in').value)">Run</button>
            <button class="btn secondary" style="padding:2px 6px; font-size:10px;" onclick="document.getElementById('desk-exhaustion-drawer').innerHTML=''">✕</button>
          </div>
        </div>
        <div style="margin-bottom:4px; color:var(--text-main);">${ex.action_note}</div>
        <div style="color:var(--text-muted); margin-bottom:4px;">RSI(2) <b>${ex.rsi2}</b> · RSI(14) <b>${ex.rsi14}</b> · Z(20SMA) <b>${ex.z_sma20}σ</b> · RVOL <b>${ex.rvol ?? 'n/a'}x</b> · Range pos <b>${ex.close_in_range_pct}%</b> · Put Wall <b>$${ex.put_wall ?? 'n/a'}</b> · Floors below: <b>${(ex.air_pocket_supports_below || []).map(x=>'$'+x).join(', ') || 'none'}</b></div>
        ${hzLine ? `<div style="color:var(--text-main); margin-bottom:6px;">📊 20y Analogs (&le;${d.analogs_20y.threshold_2d_pct}% 2d, n=${d.analogs_20y.n_events}): ${hzLine} · 21d med retest <b>${d.analogs_20y.median_21d_further_dip_pct ?? 0}%</b></div>` : ''}
        ${stRows ? `<table style="width:100%; border-collapse:collapse; font-size:10.5px;"><thead><tr style="border-bottom:1px solid var(--border); color:var(--text-muted);"><th style="text-align:left; padding:3px 7px;">Contract</th><th style="text-align:right; padding:3px 7px;">Cost</th><th style="text-align:right; padding:3px 7px;">Theta</th><th style="text-align:right; padding:3px 7px;">Move for +$${d.target_profit_usd}</th><th style="text-align:right; padding:3px 7px;">Mon +2%</th><th style="text-align:right; padding:3px 7px;">Dip -5% → d25 +2%</th></tr></thead><tbody>${stRows}</tbody></table>` : ''}
      </div>`;
    } catch (e) { host.innerHTML = ''; }
  },

  /**
   * Write a memoised block into a stable element, and skip the write entirely when memoRender
   * hands back the string it produced last time. Comparing the cached HTML to what is already in
   * the DOM is what keeps the poll from re-parsing a 2-4k subtree every 6s, while still honouring
   * the memo contract at memoRender().
   */
  _writeMemo(elId, key, data, fn) {
    const html = this.memoRender(key, data, fn);
    const el = document.getElementById(elId);
    if (el && el.innerHTML !== html) el.innerHTML = html;
  },

  /**
   * The 6s poll path. Touches ONLY the three areas that actually change between polls:
   *   1. the market-status pill and the SPY/QQQ/VIX strip
   *   2. the regime strip and the bat signal (stable divs, memo-skipped)
   *   3. the funnel counts and the six sub-tab count badges
   * Everything else -- the opportunity cards, the alerts table, the positions/feedback forms,
   * the coverage and missed-moves panels -- is rebuilt by its controller, which is what stops a
   * twice-a-minute teardown of ~900 lines of DOM.
   */
  _patchLive() {
    const data = this._lastTodayData || {};
    const pulse = data.market_pulse || {};
    const regime = data.market_regime || {};
    const panel = data.action_panel || {};
    const topOpps = this._list(data.top_opportunities);
    const alerts = this._list(data.actionable_alerts);
    const feedback = data.feedback_loop || {};
    const openPositions = this._list(feedback.open_positions);
    const closedPositions = this._list(feedback.closed_positions);
    const cov = this._lastCoverageData || {};
    const mm = this._lastMissedMovesData || {};
    const capDeferred = this._list(cov.deep_cap_deferred);
    const watchNoDeep = this._list(cov.watch_no_deep);
    const missedList = this._list(mm.missed_moves);
    const radar = this._list(panel.event_radar);
    const f = data.funnel || {};

    // 1. market pill + indices strip
    const pill = document.getElementById('desk-market-pill');
    if (pill) pill.className = `pill ${this._phaseTone(pulse)}`;
    this._setText('desk-market-status-text', pulse.market_status_text || '🟢 CONTINUOUS SURVEILLANCE ACTIVE');
    this._setText('desk-spy-px', pulse.spy ? `$${pulse.spy.toFixed(2)}` : '–');
    this._setText('desk-qqq-px', pulse.qqq ? `$${pulse.qqq.toFixed(2)}` : '–');
    this._setText('desk-vix-px', pulse.vix ? `${pulse.vix.toFixed(2)}` : '–');
    const vixEl = document.getElementById('desk-vix-px');
    if (vixEl) vixEl.style.color = (pulse.vix || 0) > 20 ? 'var(--rose-light)' : 'var(--green)';

    // 2. regime strip + bat signal
    this._writeMemo('desk-regime-strip', 'regime_strip', regime, (r) => this.renderRegimeStrip(r));
    this._writeMemo('desk-bat-signal', 'bat_signal', panel, (p) => this.renderBatSignal(p));
    this._renderExecutiveBrief(data.executive_brief);
    const activeFlow = data.etf_flow || this._etfFlowData || null;
    if (activeFlow) {
      this._writeMemo('desk-macro-flow', 'etf_flow_bar', { f: activeFlow, t: this._todaySubTab }, (x) => this.renderEtfFlowBar(x.f));
      const shortLbl = this.formatRegimeLabel(activeFlow, true);
      this._setText('subtab-regime-flow', shortLbl);
      this._setText('desk-top-regime-flow', shortLbl);
      if (this._todaySubTab === 'flow') {
        this._writeMemo('subtab-flow-container', 'etf_flow_tab', activeFlow, (f0) => this.renderEtfFlowTab(f0));
      }
    }
    this._refreshDeployPlan();
    this._refreshMacro();
    this._refreshAlertSetups();
    this._refreshThesis();
    this._refreshRegimeLane();

    // 3. funnel counts
    this._setText('desk-funnel-alerts', f.alerts || 0);
    this._setText('desk-funnel-local-done', f.local_done || 0);
    this._setText('desk-funnel-local-pass', f.local_pass || 0);
    this._setText('desk-funnel-measured', f.measured || 0);
    this._setText('desk-funnel-deep-queued', f.deep_queued || 0);
    this._setText('desk-funnel-deep-done', f.deep_done || 0);
    this._setText('desk-funnel-actionable', f.executable !== undefined ? f.executable : (f.screener_actionable || 0));

    // 3b. the six sub-tab count badges
    this._setText('subtab-count-opps', topOpps.length);
    this._setText('subtab-count-alerts', alerts.length);
    this._setText('subtab-count-positions-open', openPositions.length);
    this._setText('subtab-count-positions-closed', closedPositions.length);
    this._setText('subtab-count-coverage', capDeferred.length);
    this._setText('subtab-count-coverage-stalking', watchNoDeep.length);
    this._setText('subtab-count-missed', missedList.length);
    this._setText('subtab-count-radar', radar.length ? '!' : '0');
  },

  /**
   * The full commit: sub-tab switches, filter changes, and every controller reload.
   * Preserves the window scroll and the focused control across the swap, and puts back anything
   * the user typed into a feedback form.
   */
  _renderFull(html) {
    const cont = document.getElementById('today-content-container');
    if (!cont) return;

    // #today-content-container has no overflow rule anywhere in the CSS, so the WINDOW is the
    // scroller: reading cont.scrollTop was always 0 and the restore never ran.
    const prevScroll = window.scrollY || 0;
    const prevFocusId = document.activeElement && document.activeElement.id;
    const dirty = this._captureDirtyFeedback();

    cont.innerHTML = html;

    this._restoreDirtyFeedback(dirty);
    if (prevFocusId) {
      const refocus = document.getElementById(prevFocusId);
      if (refocus && typeof refocus.focus === 'function') refocus.focus();
    }
    // Last: focus() scrolls the element into view and would otherwise win.
    if (prevScroll > 0) window.scrollTo(0, prevScroll);

    this._bindFeedbackDirtyGuard(cont);
    this._restoreSide();
  },

  /**
   * Event-delegated dirty tracking. The forms are re-created on every full render, so per-element
   * listeners would have to be re-attached each time; one pair of listeners on the container
   * covers every current and future #fb-* control.
   *
   * `input` fires as the user types; `change` covers the grade <select>, which never fires
   * `input` and is therefore invisible to the silent guard at the top of loadToday.
   */
  _bindFeedbackDirtyGuard(cont) {
    if (this._feedbackGuardBound || !cont || typeof cont.addEventListener !== 'function') return;
    const mark = (ev) => {
      const id = ev && ev.target && ev.target.id;
      if (id && /^fb-(grade|notes|lesson)-/.test(id)) this._dirtyFeedbackIds.add(id);
    };
    cont.addEventListener('input', mark);
    cont.addEventListener('change', mark);
    this._feedbackGuardBound = true;
  },

  _captureDirtyFeedback() {
    const saved = {};
    this._dirtyFeedbackIds.forEach((id) => {
      const el = document.getElementById(id);
      if (el && 'value' in el) saved[id] = el.value;
    });
    return saved;
  },

  _restoreDirtyFeedback(saved) {
    Object.keys(saved).forEach((id) => {
      const el = document.getElementById(id);
      if (el && 'value' in el) el.value = saved[id];
    });
  },

  setTodaySubTab(tab) {
    this._todaySubTab = tab || 'opps';
    this.loadToday();
  },

  setOppsFilter(filter) {
    this._oppsFilter = filter || 'ALL';
    this.loadToday();
  },

  async openActionablePosition(ticker, side, entry, stop, target, vehicle, notes) {
    const sym = (ticker || '').toUpperCase();
    const entryPx = parseFloat(entry) || 0;
    const stopPx = parseFloat(stop) || 0;
    const targetPx = parseFloat(target) || 0;
    if (!confirm(`🚀 Confirm OPENING ${side} Position on $${sym}?\n\n• Entry: $${entryPx.toFixed(2)}\n• Stop Loss: $${stopPx.toFixed(2)}\n• Target 1: $${targetPx.toFixed(2)}\n• Vehicle: ${vehicle || 'Equity'}\n\nThis will start live position surveillance and R-accounting.`)) return;

    try {
      const res = await fetch('/api/desk/actionable-position', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ticker: sym,
          side: side.toUpperCase(),
          strategy: 'Swing',
          entry_price: entryPx,
          stop: stopPx,
          target: targetPx,
          quantity: 100,
          instrument_type: vehicle && vehicle.toLowerCase().includes('spread') ? 'OPTION' : 'EQUITY',
          notes: notes || `Opened from Actionable Opportunity Cockpit (${vehicle || 'Equity'})`
        })
      });
      const data = await res.json();
      if (data.status === 'ok') {
        alert(`✅ Position opened for $${sym}!\nSurveillance active in Position Monitor & Alert DB.`);
        this._todaySubTab = 'positions';
        this.loadToday();
      } else {
        alert(`⚠️ Could not open position: ${data.message || data.error}`);
      }
    } catch (err) {
      alert(`Error opening position: ${err}`);
    }
  },

  async managePosition(ticker, action, price = null, reason = null) {
    const sym = (ticker || '').toUpperCase();
    const actionLabels = {
      'SCALE_50': '🎯 Scale 50% Profit at Target 1 and Ratchet Runner Stop to Breakeven',
      'TRAIL_BE': '🛡️ Ratchet Stop to Break-Even (Lock Zero-Risk)',
      'CLOSE': '🛑 Close and Flatten Position'
    };
    if (!confirm(`Execute action on $${sym}:\n${actionLabels[action] || action}?`)) return;

    try {
      const res = await fetch('/api/desk/manage-position', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ticker: sym,
          action: action,
          price: price ? parseFloat(price) : null,
          reason: reason || actionLabels[action]
        })
      });
      const data = await res.json();
      if (data.status === 'ok') {
        alert(`✅ ${data.message}`);
        this.loadToday();
      } else {
        alert(`⚠️ Action failed: ${data.message || data.error}`);
      }
    } catch (err) {
      alert(`Error executing action: ${err}`);
    }
  },

  async saveFeedbackNotes(tradeId, ticker) {
    const gradeEl = document.getElementById(`fb-grade-${tradeId}`);
    const notesEl = document.getElementById(`fb-notes-${tradeId}`);
    const lessonEl = document.getElementById(`fb-lesson-${tradeId}`);
    const btn = document.getElementById(`fb-save-btn-${tradeId}`);

    const grade = gradeEl ? gradeEl.value : null;
    const notes = notesEl ? notesEl.value : '';
    const lesson = lessonEl ? lessonEl.value : '';

    if (btn) btn.innerText = '💾 Saving...';

    try {
      const res = await fetch('/api/desk/feedback-loop/notes', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          trade_id: String(tradeId),
          ticker: ticker,
          grade: grade,
          notes: notes,
          lesson: lesson
        })
      });
      const data = await res.json();
      if (data.status === 'ok') {
        if (btn) {
          btn.innerText = '✅ Saved';
          btn.style.color = 'var(--green)';
          setTimeout(() => {
            btn.innerText = 'Save Notes';
            btn.style.color = '';
          }, 2000);
        }
      } else {
        alert(`Failed saving notes: ${data.error}`);
        if (btn) btn.innerText = 'Save Notes';
      }
    } catch (err) {
      alert(`Error saving feedback note: ${err}`);
      if (btn) btn.innerText = 'Save Notes';
    }
  },

  async loadToday(silent = false, force = false) {
    const now = Date.now();
    if (this._isPollingToday) {
      if (this._pollingStartedAt && (now - this._pollingStartedAt) > 10000) {
        console.warn('⚠️ Prior Today polling timed out after 10s. Resetting lock.');
        this._isPollingToday = false;
      } else {
        // Skip poll because prior request is still in flight
        return;
      }
    }
    this._isPollingToday = true;
    this._pollingStartedAt = now;

    // Load skeleton into container if empty and not a background silent poll
    const cont = document.getElementById('today-content-container');
    if (cont && !cont.innerHTML.trim() && !silent) {
      cont.innerHTML = this.renderSkeleton();
    }

    try {
      // Primary fast operational feeds: all served from instant in-memory cache (<50ms)
      const todayUrl = force ? '/api/desk/today?force=true' : '/api/desk/today';
      const requests = [
        window.AppApi.request(todayUrl, { timeoutMs: 30000 }),
        window.AppApi.request('/api/desk/coverage', { timeoutMs: 6000 }).catch(() => null),
        window.AppApi.request('/api/desk/missed-moves', { timeoutMs: 6000 }).catch(() => null),
      ];

      // Fetch feedback-loop lazily ONLY when on positions subtab
      let feedbackPromise = Promise.resolve(this._lastFeedbackData || null);
      if (this._todaySubTab === 'positions' && !silent) {
        feedbackPromise = window.AppApi.request('/api/desk/feedback-loop', { timeoutMs: 8000 }).catch(() => null);
      }

      // Fetch morning-briefing lazily ONLY when on briefing subtab
      let briefingPromise = Promise.resolve(this._lastBriefingData || null);
      if (this._todaySubTab === 'briefing' && !silent) {
        briefingPromise = window.AppApi.request('/api/desk/morning-briefing', { timeoutMs: 8000 }).catch(() => null);
      }

      let [todayData, coverageData, missedMovesData] = await Promise.all(requests);
      const ticketsData = await Promise.resolve(window.AppApi.request('/api/desk/tickets', { timeoutMs: 6000 })).catch(() => null);
      const ticketList = (ticketsData && ticketsData.tickets) || [];
      const feedbackData = await feedbackPromise;
      const briefingData = await briefingPromise;

      // If Today payload is building in flight, recover gracefully:
      if (todayData && todayData.error && String(todayData.error).includes('in flight')) {
        if (this._lastTodayData && !this._lastTodayData.error) {
          todayData = this._lastTodayData;
        } else if (!silent) {
          const cont = document.getElementById('today-content-container');
          if (cont) {
            cont.innerHTML = `
              <div class="station-card" style="padding:32px; text-align:center; max-width:600px; margin:40px auto;">
                <div style="font-size:24px; margin-bottom:12px;">⚡</div>
                <div style="font-size:14px; font-weight:800; color:var(--text-main); margin-bottom:8px;">
                  Today Desk Synthesis In Progress
                </div>
                <div style="font-size:12px; color:var(--text-muted); margin-bottom:16px;">
                  The market background engine is assembling fresh opportunities and regime metrics. Refreshing in a moment...
                </div>
                <div class="loading-spinner" style="margin:0 auto;"></div>
              </div>
            `;
          }
          setTimeout(() => {
            if (!this._isPollingToday) this.loadToday(false);
          }, 1500);
          return;
        }
      }

      if (feedbackData) this._lastFeedbackData = feedbackData;
      if (briefingData) this._lastBriefingData = briefingData;
      this._lastTodayData = todayData;
      if (todayData && todayData.etf_flow) this._etfFlowData = todayData.etf_flow;
      this._lastCoverageData = coverageData;
      this._lastMissedMovesData = missedMovesData;

      if (silent) {
        // The poll writes into the three live areas and nothing else. Building the ~900-line
        // desk string and throwing it away would be the cost with none of the benefit.
        this._patchLive();
        return;
      }

      const pulse = (todayData && todayData.market_pulse) || {};
      // One rule, one place: _phaseTone is what the poll writes into the pill, so the reloaded
      // desk has to use the same helper or the two paths disagree on the tone.
      const phaseBadgeTone = this._phaseTone(pulse);
      // A feed can hand back a list with null holes. Without this the very first filter throws,
      // and because the 6s poll is silent the whole desk then freezes with no visible error.
      const topOpps = this._list((todayData && todayData.top_opportunities) || (briefingData && briefingData.tier1_actionable));
      const actionableAlerts = this._list((todayData && todayData.actionable_alerts));
      const feedback = feedbackData || (todayData && todayData.feedback_loop) || {};
      const openPositions = this._list(feedback.open_positions);
      const closedPositions = this._list(feedback.closed_positions);
      const scorecard = feedback.scorecard || {};

      const inZoneOpps = topOpps.filter(o => o.in_zone);
      const coilingOpps = topOpps.filter(o => !o.in_zone && o.priority_tier <= 2);
      const armedOpps = topOpps.filter(o => o && o.trade_state && o.trade_state.state !== 'NO_TRADE');
      const rrFloor = Number(todayData && todayData.rr_gates && todayData.rr_gates.values && todayData.rr_gates.values.rr_market_min) || 2.0;

      // Sub-tab badge counts, computed once through _list() exactly as _patchLive() computes them.
      // They used to be re-derived inline with a raw `.length`, so a null hole made a controller
      // reload show N and the next poll silently rewrite the badge to N-1.
      const capDeferred = this._list(coverageData && coverageData.deep_cap_deferred);
      const watchNoDeep = this._list(coverageData && coverageData.watch_no_deep);
      const missedList = this._list(missedMovesData && missedMovesData.missed_moves);
      const radar = this._list(todayData && todayData.action_panel && todayData.action_panel.event_radar);

      const activeTab = this._todaySubTab || 'opps';
      const oppFilter = this._oppsFilter || 'ALL';

      let filteredOpps = [...topOpps];
      if (oppFilter === 'IN_ZONE') filteredOpps = inZoneOpps;
      else if (oppFilter === 'COILING') filteredOpps = coilingOpps;
      else if (oppFilter === 'ARMED') filteredOpps = armedOpps;
      const executableOpps = filteredOpps.filter(o => o && o.is_actionable === true && o.needs_deep_research !== true);
      const shadowOpps = filteredOpps.filter(o => o && (o.needs_deep_research === true || (o.stage && o.stage !== 'DEEP_RESEARCH')));

      let html = `<div style="display:flex; flex-direction:column; gap:16px;">`;

      // =========================================================================
      // 1. LIVE MARKET DYNAMICS & SURVEILLANCE PULSE BAR
      // =========================================================================
      const marketText = pulse.market_status_text || '🟢 CONTINUOUS SURVEILLANCE ACTIVE';
      const spyPx = pulse.spy ? `$${pulse.spy.toFixed(2)}` : '–';
      const qqqPx = pulse.qqq ? `$${pulse.qqq.toFixed(2)}` : '–';
      const vixPx = pulse.vix ? `${pulse.vix.toFixed(2)}` : '–';

      const regime = todayData.market_regime || {};
      const actionPanel = todayData.action_panel || {};
      // Memoised, and wrapped in stable divs so the poll can write the new string straight into
      // the DOM: identical payloads render once per 6s poll instead of re-parsing these subtrees
      // every cycle, and a changed payload updates the div without rebuilding the desk.
      html += `<div id="desk-regime-strip">${this.memoRender('regime_strip', regime, (r) => this.renderRegimeStrip(r))}</div>`;
      html += `<div id="desk-bat-signal">${this.memoRender('bat_signal', actionPanel, (p) => this.renderBatSignal(p))}</div>`;
      html += `<div id="desk-premarket"></div>`;
      html += `<div id="desk-exec-brief" style="display:contents;">${this.memoRender('exec_brief', todayData.executive_brief || null, (b) => this.renderExecutiveBrief(b))}</div>`;
      html += `<div id="desk-macro-flow">${this.renderEtfFlowBar(todayData.etf_flow)}</div>`;
      html += `<div id="desk-macro"></div>`;
      html += `<div id="desk-deploy-plan"></div>`;
      html += `<div id="desk-alert-setups"></div>`;
      html += `<div id="desk-regime-lane"></div>`;
      html += `<div id="desk-thesis"></div>`;

      html += `
      <div class="station-card" style="padding:14px 20px; border-left:4px solid var(--cyan-glow); background:linear-gradient(180deg, rgba(6,182,212,0.06) 0%, var(--bg-surface) 100%);">
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:14px;">
          
          <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
            <div style="font-size:22px;">⚡</div>
            <div>
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:15px; font-weight:800; letter-spacing:0.5px; color:var(--text-main);">
                  MARKET DYNAMICS &amp; EXECUTION COCKPIT
                </span>
                <span id="desk-market-pill" class="pill ${phaseBadgeTone}" style="font-weight:800; font-size:10px;">
                  <span class="dot pulse"></span> <span id="desk-market-status-text">${marketText}</span>
                </span>
              </div>
              <div style="font-size:11.5px; color:var(--text-muted); margin-top:3px;">
                Continuous Screening across Schwab 1000 &amp; TradingView · Live Quotes · Proximity &amp; R:R Updates
              </div>
            </div>
          </div>

          <!-- Market Indices Strip -->
          <div style="display:flex; align-items:center; gap:14px; flex-wrap:wrap;">
            <div style="display:flex; gap:10px; align-items:center; background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:6px 14px;">
               <div style="font-size:11px; font-family:var(--font-mono);"><span style="color:var(--text-muted); font-weight:700;">SPY</span> <b id="desk-spy-px" style="color:var(--text-main);">${spyPx}</b></div>
              <div style="color:var(--border);">|</div>
              <div style="font-size:11px; font-family:var(--font-mono);"><span style="color:var(--text-muted); font-weight:700;">QQQ</span> <b id="desk-qqq-px" style="color:var(--text-main);">${qqqPx}</b></div>
              <div style="color:var(--border);">|</div>
              <div style="font-size:11px; font-family:var(--font-mono);"><span style="color:var(--text-muted); font-weight:700;">VIX</span> <b id="desk-vix-px" style="color:${(pulse.vix || 0) > 20 ? 'var(--rose-light)' : 'var(--green)'};">${vixPx}</b></div>
            </div>

            ${(todayData && todayData.etf_flow) ? `
            <div onclick="AppDesk.setTodaySubTab('flow')" style="cursor:pointer; display:flex; gap:6px; align-items:center; background:var(--bg-main); border:1px solid rgba(6,182,212,0.45); border-radius:8px; padding:6px 12px;" title="Click to view Big 4 Macro Flow & GEX Dashboard">
              <span id="desk-top-regime-flow" style="font-size:11px; font-weight:800; color:var(--cyan-light); font-family:var(--font-mono);">${this.formatRegimeLabel(todayData.etf_flow, true)}</span>
            </div>
            ` : ''}

            <button class="btn secondary" style="font-size:11px; padding:6px 12px; font-weight:700; display:inline-flex; align-items:center; gap:5px;" onclick="AppDesk.loadToday(false, true)">
              🔄 <span>Refresh Live</span>
            </button>
          </div>

        </div>

        <!-- Pipeline Funnel Summary Strip (Task B2) -->
        ${(todayData && todayData.funnel) ? `
        <div style="display:flex; align-items:center; justify-content:space-between; gap:10px; margin-top:12px; padding:8px 14px; background:var(--bg-main); border:1px solid var(--border); border-radius:8px; font-size:11.5px; flex-wrap:wrap;">
          <div style="font-weight:800; color:var(--text-muted); font-size:10px; text-transform:uppercase; letter-spacing:0.5px; display:flex; align-items:center; gap:5px;">
            <span>⚡ PIPELINE FUNNEL:</span>
          </div>
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; font-family:var(--font-mono); font-size:11px;">
            <span>Alerts: <b id="desk-funnel-alerts" style="color:var(--text-main);">${todayData.funnel.alerts || 0}</b></span>
            <span style="color:var(--text-muted);">➔</span>
            <span>Local Done: <b id="desk-funnel-local-done" style="color:var(--text-main);">${todayData.funnel.local_done || 0}</b></span>
            <span style="color:var(--text-muted);">➔</span>
            <span>Local PASS: <b id="desk-funnel-local-pass" style="color:var(--cyan);">${todayData.funnel.local_pass || 0}</b></span>
            <span style="color:var(--text-muted);">➔</span>
            <span>Measured: <b id="desk-funnel-measured" style="color:var(--purple-light);">${todayData.funnel.measured || 0}</b></span>
            <span style="color:var(--text-muted);">➔</span>
            <span>Deep Queued: <b id="desk-funnel-deep-queued" style="color:var(--amber);">${todayData.funnel.deep_queued || 0}</b></span>
            <span style="color:var(--text-muted);">➔</span>
            <span>Deep Done: <b id="desk-funnel-deep-done" style="color:var(--blue-light);">${todayData.funnel.deep_done || 0}</b></span>
            <span style="color:var(--text-muted);">➔</span>
            <span>Executable: <b id="desk-funnel-actionable" style="color:var(--green); font-size:12px;" title="Deep-research rows passing the canonical execution gate">${todayData.funnel.executable !== undefined ? todayData.funnel.executable : (todayData.funnel.screener_actionable || 0)}</b></span>
          </div>
        </div>` : ''}

        <!-- Cockpit Primary Navigation Tabs -->
        <div style="display:flex; gap:8px; margin-top:14px; padding-top:12px; border-top:1px solid var(--border); flex-wrap:wrap;">
          <button id="subtab-today-opps" class="btn ${activeTab === 'opps' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('opps')">
            🎯 Opportunity Board (<span id="subtab-count-opps">${topOpps.length}</span>)
          </button>
          <button id="subtab-today-briefing" class="btn ${activeTab === 'briefing' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('briefing')">
            Morning Briefing
          </button>
          <button id="subtab-today-alerts" class="btn ${activeTab === 'alerts' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('alerts')">
            🚨 Actionable Alerts (<span id="subtab-count-alerts">${actionableAlerts.length}</span>)
          </button>
          <button id="subtab-today-feedback" class="btn ${activeTab === 'positions' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('positions')">
            📊 Positions &amp; Feedback Loop (<span id="subtab-count-positions-open">${openPositions.length}</span> Open · <span id="subtab-count-positions-closed">${closedPositions.length}</span> Evaluated)
          </button>
          <button id="subtab-today-coverage" class="btn ${activeTab === 'coverage' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('coverage')">
            🛡️ Pipeline Coverage &amp; Deferrals (<span id="subtab-count-coverage">${capDeferred.length}</span> Deferred · <span id="subtab-count-coverage-stalking">${watchNoDeep.length}</span> Stalking)
          </button>
          <button id="subtab-today-tickets" class="btn ${activeTab === 'tickets' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('tickets')">
            🎟️ Tickets (<span id="subtab-count-tickets">${ticketList.length}</span>)
          </button>
          <button id="subtab-today-missed" class="btn ${activeTab === 'missed_moves' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('missed_moves')">
            📉 Missed Moves (<span id="subtab-count-missed">${missedList.length}</span>)
          </button>
          <button id="subtab-today-radar" class="btn ${activeTab === 'radar' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px;" onclick="AppDesk.setTodaySubTab('radar')" title="Drastic movers with their cause and their impact on your book, plus your own setup performance">
            📡 Event Radar &amp; Calibration (<span id="subtab-count-radar">${radar.length ? '!' : '0'}</span>)
          </button>
          <button id="subtab-today-flow" class="btn ${activeTab === 'flow' ? '' : 'secondary'}" style="font-size:12px; font-weight:800; padding:6px 16px; border-color:rgba(6,182,212,0.45); color:var(--cyan-light);" onclick="AppDesk.setTodaySubTab('flow')" title="Institutional Dealer Gamma Exposure (GEX) &amp; Order Flow for SPY, QQQ, IWM, SMH">
            🌊 Big 4 Macro Flow &amp; GEX (<span id="subtab-regime-flow">${todayData && todayData.etf_flow ? this.formatRegimeLabel(todayData.etf_flow, true) : 'LIVE'}</span>)
          </button>
        </div>
      </div>
      `;

      // =========================================================================
      // 2a. SUBTAB: BIG 4 ETF MACRO FLOW & DEALER GAMMA (GEX)
      // =========================================================================
      if (activeTab === 'flow') {
        html += `<div id="subtab-flow-container">${this.renderEtfFlowTab(todayData.etf_flow)}</div>`;
      }

      // =========================================================================
      // 2b. SUBTAB: EVENT RADAR & CALIBRATION
      // =========================================================================
      if (activeTab === 'radar') {
        html += this.memoRender('radar_calib', todayData.action_panel || {}, (p) => this.renderRadarAndCalibration(p));
      }

      // =========================================================================
      // 2. SUBTAB: ACTIONABLE OPPORTUNITIES (PROPER DEEP RESEARCH & SCREENING)
      // =========================================================================
      if (activeTab === 'opps') {
        html += `
        <div class="station-card" style="padding:16px 20px;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:14px;">
            <div>
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:18px;">🎯</span>
                <span style="font-size:14px; font-weight:900; color:var(--text-main); letter-spacing:0.5px;">
                  OPPORTUNITY BOARD
                </span>
                <span class="pill cyan" style="font-weight:800; font-size:10px;">${filteredOpps.length} shown</span>
                <span class="pill green" style="font-weight:800; font-size:10px;" title="Rows with a completed deep-research artifact that pass the canonical execution gate">${executableOpps.length} executable</span>
                <span class="pill" style="font-weight:800; font-size:10px;" title="Screener/PEAD candidates visible for monitoring; deep research is required before execution">${shadowOpps.length} shadow</span>
              </div>
              <div style="font-size:11px; color:var(--text-muted); margin-top:3px;">
                Deep-research executions plus screener/PEAD shadow candidates. Only gate-passing deep-research rows unlock 🚀; shadow rows require 🔬 first. ARMED is limit geometry, not permission to trade.
              </div>
            </div>

            <!-- Opportunity Filter Buttons -->
            <div style="display:flex; gap:6px; flex-wrap:wrap;">
              <button class="btn ${oppFilter === 'ALL' ? '' : 'secondary'}" style="padding:4px 10px; font-size:11px;" onclick="AppDesk.setOppsFilter('ALL')">All (${topOpps.length})</button>
              <button class="btn ${oppFilter === 'IN_ZONE' ? '' : 'secondary'}" style="padding:4px 10px; font-size:11px;" onclick="AppDesk.setOppsFilter('IN_ZONE')">🎯 In Entry Zone (${inZoneOpps.length})</button>
              <button class="btn ${oppFilter === 'COILING' ? '' : 'secondary'}" style="padding:4px 10px; font-size:11px;" onclick="AppDesk.setOppsFilter('COILING')">⚡ Coiling Triggers (${coilingOpps.length})</button>
              <button class="btn ${oppFilter === 'ARMED' ? '' : 'secondary'}" style="padding:4px 10px; font-size:11px;" onclick="AppDesk.setOppsFilter('ARMED')">🎯 Actionable / Armed (${armedOpps.length})</button>
            </div>
          </div>

          <!-- Closest to Gate Strip (Task d7) -->
          ${(todayData && todayData.closest_to_gate && todayData.closest_to_gate.length > 0) ? `
          <div style="margin-bottom:14px; background:rgba(245,158,11,0.06); border:1px solid rgba(245,158,11,0.25); border-radius:8px; padding:10px 14px;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
              <div style="font-size:11.5px; font-weight:800; color:var(--amber);">
                ⏳ CLOSEST TO GATE (${todayData.closest_to_gate.length} Setups Missing Exactly 1 Condition)
              </div>
              <span style="font-size:10.5px; color:var(--text-muted);">One condition away from actionable · Click setup to open Dossier & Plan</span>
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
              ${this._list(todayData.closest_to_gate).map(c => {
                const repDate = (c.date && c.date !== '–') ? c.date.substring(0, 10) : 'latest';
                return `
                <div class="closest-gate-pill"
                     onclick="if(window.AppSwing && typeof window.AppSwing.openReportModal === 'function'){ window.AppSwing.openReportModal('${repDate}', '${c.ticker}', 'plan', event); } else { window.location.href='/research/${c.ticker}'; }"
                     onmouseenter="this.style.borderColor='rgba(245,158,11,0.7)'; this.style.background='rgba(245,158,11,0.12)'; this.style.transform='translateY(-1px)';"
                     onmouseleave="this.style.borderColor='var(--border)'; this.style.background='var(--bg-surface)'; this.style.transform='none';"
                     title="${c.ticker} · Click to open Dossier & Tactical Plan (Missing: ${c.missing_condition})"
                     style="background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:5px 9px; font-size:11px; display:inline-flex; align-items:center; gap:6px; cursor:pointer; transition:all 0.15s ease; box-shadow:0 1px 3px rgba(0,0,0,0.15); user-select:none;">
                  <b style="color:var(--cyan); font-family:var(--font-mono); font-size:11.5px;">${c.ticker}</b>
                  ${c.last_price ? `<span style="color:var(--text-main); font-family:var(--font-mono); font-size:10.5px; font-weight:700;">$${parseFloat(c.last_price).toFixed(2)}</span>` : ''}
                  ${(c.dist !== undefined && c.dist !== null) ? `<span style="color:${c.dist === 0 ? 'var(--green)' : 'var(--text-muted)'}; font-family:var(--font-mono); font-size:10px; font-weight:600;">${c.dist === 0 ? '🎯 In Zone' : (c.dist > 0 ? `+${parseFloat(c.dist).toFixed(1)}%` : `${parseFloat(c.dist).toFixed(1)}%`)}</span>` : ''}
                  ${c.wait_for ? `<span style="color:var(--cyan); font-family:var(--font-mono); font-size:10px; font-weight:700;">(${c.wait_for})</span>` : ''}
                  <span style="color:var(--amber); font-size:10px; font-weight:600;">⚠️ ${c.missing_condition}</span>
                  <a href="/research/${c.ticker}" target="_blank" onclick="event.stopPropagation();" title="Open /research/${c.ticker} in new tab" style="color:var(--text-muted); font-size:10.5px; margin-left:2px; text-decoration:none; opacity:0.75;" onmouseenter="this.style.opacity='1'; this.style.color='var(--cyan)';" onmouseleave="this.style.opacity='0.75'; this.style.color='var(--text-muted)';">↗</a>
                </div>
              `;}).join('')}
            </div>
          </div>` : ''}

          <!-- Opportunities Table: one row per setup. A click/Enter opens the deep-research dossier modal;
               ⌘/Ctrl-click or middle-click opens the standalone /research/<ticker> page instead. -->
          <div style="font-size:10.5px; color:var(--text-muted); margin-bottom:6px;">
            Click a row for the deep research dossier · ⌘/Ctrl-click or middle-click opens it in a new tab
          </div>
          <div style="overflow-x:auto;">
            <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px; min-width:940px;">
              <thead>
                <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border);">
                  <th style="padding:8px 10px; text-align:left;">Symbol</th>
                  <th style="padding:8px 10px; text-align:left;">Side</th>
                  <th style="padding:8px 10px; text-align:left;">State</th>
                  <th style="padding:8px 10px; text-align:right;">Spot</th>
                  <th style="padding:8px 10px; text-align:right;">Dist %</th>
                  <th style="padding:8px 10px; text-align:right;">Entry Zone</th>
                  <th style="padding:8px 10px; text-align:right;">Stop</th>
                  <th style="padding:8px 10px; text-align:right;">T1</th>
                  <th style="padding:8px 10px; text-align:right;">R:R</th>
                  <th style="padding:8px 10px; text-align:left;">Vehicle / Plan</th>
                  <th class="sticky-right" style="padding:8px 10px; text-align:right;">Actions</th>
                </tr>
              </thead>
              <tbody>
        `;

        const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
        const jsStr = (v) => esc(JSON.stringify(String(v == null ? '' : v)));

        if (filteredOpps.length === 0) {
          html += `
            <tr><td colspan="11" style="text-align:center; padding:24px; color:var(--text-muted); font-size:12px;">
              No setups matching filter "${esc(oppFilter)}". Check all opportunities or launch deep research from Radar.
            </td></tr>
          `;
        } else {
          filteredOpps.forEach(opp => {
            const sym = opp.ticker || '';
            const spot = opp.spot_price ? `$${parseFloat(opp.spot_price).toFixed(2)}` : '–';
            const repDate = opp.report_date || 'latest';
            const dist = opp.dist_pct !== null && opp.dist_pct !== undefined ? opp.dist_pct : 0.0;
            const distTxt = opp.in_zone ? '🎯 IN ZONE' : (dist > 0 ? `+${dist.toFixed(2)}%` : `${dist.toFixed(2)}%`);
            const distTone = opp.in_zone ? 'var(--green)' : (Math.abs(dist) <= 1.5 ? 'var(--cyan)' : 'var(--amber)');

            const sideTone = opp.side === 'LONG' ? 'var(--green)' : 'var(--rose-light)';
            const rrTxt = opp.live_rr > 0 ? `R:R ${opp.live_rr.toFixed(2)}:1` : '–';

            // Deterministic risk cross-check: already held / earnings blackout / cluster / chasing / weak R:R
            const riskEntry = ((todayData.action_panel || {}).risk_flags || {})[sym.toUpperCase()];
            const riskChips = (riskEntry && riskEntry.flags) ? riskEntry.flags.map(f => `
              <span title="${esc(f.label)}${f.note ? ' — ' + esc(f.note) : ''}" style="font-size:11px; cursor:help;">${f.tone === 'rose' ? '⛔' : (f.tone === 'cyan' ? '👤' : '⚠️')}</span>`).join('') : '';

            const rrTone = !(opp.live_rr > 0) ? 'var(--text-muted)' : (opp.live_rr < rrFloor ? 'var(--amber)' : 'var(--green)');

            // One visible caveat per row; the full blueprint + PM thesis lives in the row tooltip.
            const gate = (opp.gate_reasons && opp.gate_reasons[0]) || '';
            const inval = opp.invalidation ? (opp.invalidation.rationale || (opp.invalidation.level ? `Breaches $${opp.invalidation.level}` : '')) : '';
            const note = gate ? `⚠️ ${gate}` : (opp.pb_message ? `⏳ ${opp.pb_message}` : (opp.wait_for ? `🎯 ${opp.wait_for}` : (inval ? `🛑 ${inval}` : ((Array.isArray(opp.pm_bullets) && opp.pm_bullets[0]) ? `• ${opp.pm_bullets[0]}` : ''))));
            const noteTone = gate || opp.pb_message ? 'var(--amber)' : (opp.wait_for ? 'var(--cyan)' : (inval ? 'var(--rose-light)' : 'var(--text-muted)'));
            const blueprint = [
              opp.vehicle_label,
              (opp.options_plan && opp.options_plan.summary) || '',
              opp.rr_paths_text || '',
              opp.scale_plan || '',
              opp.layers_line || '',
              ...(Array.isArray(opp.pm_bullets) ? opp.pm_bullets : []).map(b => `• ${b}`),
              opp.wait_for ? `Stalk Target Limit: ${opp.wait_for}` : '',
              opp.pb_message ? `Structure Note: ${opp.pb_message}` : '',
              gate ? `Gate Blocker: ${gate}` : '',
              inval ? `Invalidation: ${inval}` : ''
            ].filter(Boolean).join(' · ');
            const rowTitle = esc(`${sym || '–'} ${opp.side || ''} · click for plan/research details · ⌘/Ctrl-click or middle-click for a new tab${blueprint ? ' · ' + blueprint : ''}`);

            const eLow = opp.entry_low ? `$${parseFloat(opp.entry_low).toFixed(2)}` : '–';
            const eHigh = opp.entry_high ? `$${parseFloat(opp.entry_high).toFixed(2)}` : '–';
            const stopVal = opp.tactical_stop ? `$${parseFloat(opp.tactical_stop).toFixed(2)}` : '–';
            const t1Val = opp.target_1 ? `$${parseFloat(opp.target_1).toFixed(2)}` : '–';
            const t2Val = opp.target_2 ? `$${parseFloat(opp.target_2).toFixed(2)}` : '–';
            const takePx = opp.entry_low || opp.spot_price;
            const canTake = opp.is_actionable === true && opp.needs_deep_research !== true;
            const takeTitle = canTake
              ? (takePx ? `Take trade at $${parseFloat(takePx).toFixed(2)}` : 'Take trade')
              : (gate ? `Gate blocked: ${gate}` : `Not actionable yet — wait for entry zone (${eLow}–${eHigh}) & gate pass`);
            const chatPrompt = `Evaluate $${sym} right now against its plan (Entry ${eLow}-${eHigh}, Stop ${stopVal}, T1 ${t1Val})${(opp.options_plan && opp.options_plan.structure) ? ' and suggested ' + opp.options_plan.structure : ''}: should I enter shares, take the defined-risk option, or wait?`;
            const stageMeta = ({
              DEEP_RESEARCH: ['🔬', '🔬 DEEP RESEARCH'],
              SCREENER_COIL: ['⚡', '⚡ SCREENER COIL · shadow until deep research'],
              SCREENER_SHORT: ['🔻', '🔻 SCREENER SHORT · shadow until deep research'],
              PEAD_DRIFT: ['📣', '📣 PEAD DRIFT · shadow until deep research'],
            })[opp.stage] || ['•', 'shadow / unverified row'];

            html += `
              <tr tabindex="0" style="cursor:pointer;" title="${rowTitle}"
                  onclick="const sel = window.getSelection && window.getSelection(); if (sel && !sel.isCollapsed && this.contains(sel.anchorNode)) return; AppSwing.openReportModal(${jsStr(repDate)}, ${jsStr(sym)}, 'plan', event)"
                  onauxclick="if (event.button === 1 && !event.target.closest('button,a')) AppSwing.openReportModal(${jsStr(repDate)}, ${jsStr(sym)}, 'plan', event)"
                  onkeydown="if ((event.key === 'Enter' || event.key === ' ') && event.target === this) { event.preventDefault(); AppSwing.openReportModal(${jsStr(repDate)}, ${jsStr(sym)}, 'plan', event); }">
                <td style="padding:8px 10px; white-space:nowrap;">
                  <b style="color:var(--cyan); font-family:var(--font-mono); font-size:13px;">${esc(sym || '–')}</b>
                  <span title="${esc(stageMeta[1])}" style="font-size:11px; margin-left:3px;">${stageMeta[0]}</span>
                  ${opp.ran_since_cut ? `<span title="Ran ${esc(opp.ran_since_cut)} since triage — candidate needs re-triage" style="font-size:10px; margin-left:2px;">🏃</span>` : ''}
                  ${riskChips ? `<span style="margin-left:4px; display:inline-flex; gap:2px;">${riskChips}</span>` : ''}
                  <div style="display:flex; align-items:center; gap:4px; margin-top:2px;">
                    <span class="pill ${String(opp.vintage || '').includes('TODAY') ? 'green' : 'cyan'}" style="font-size:9px; font-weight:800; padding:0 5px;">${esc(opp.vintage || repDate)}</span>
                    ${window.AppUtils && window.AppUtils.tradeStateBadge ? window.AppUtils.tradeStateBadge(opp.trade_state, 10) : (opp.trade_state ? `<span class="badge">${esc(opp.trade_state.label)}</span>` : '')}
                  </div>
                </td>
                <td style="padding:8px 10px; white-space:nowrap;">
                  <span class="badge" style="border-color:${sideTone}; color:${sideTone}; font-weight:800; font-size:10px; white-space:nowrap;">${esc(opp.side || '–')}</span>
                </td>
                <td style="padding:8px 10px; white-space:nowrap;">
                  <span class="badge" style="border-color:${distTone}; color:${distTone}; font-weight:800; font-size:10px; white-space:nowrap;">${esc(opp.state_label || (opp.in_zone ? '🎯 IN ZONE' : '–'))}</span>
                </td>

                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:800; white-space:nowrap;" title="Quote source: ${esc(String(opp.quote_source || 'n/a').toLowerCase())}">
                  ${spot}${String(opp.quote_source || '').toLowerCase().includes('fallback') ? ' ⚠️' : ''}
                </td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:800; color:${distTone}; white-space:nowrap;">${distTxt}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); white-space:nowrap;">${eLow}–${eHigh}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:700; color:var(--rose-light); white-space:nowrap;">${stopVal}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:700; color:var(--green); white-space:nowrap;" title="Target 2: ${t2Val}">${t1Val}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:800; color:${rrTone}; white-space:nowrap;" title="${(opp.live_rr && opp.live_rr > 0 && opp.live_rr < rrFloor) ? `Below the ${rrFloor.toFixed(1)} measured R:R floor` : 'Measured R:R at the live price'}">${rrTxt}</td>

                <td style="padding:8px 10px; max-width:340px;">
                  <div style="font-weight:700; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(opp.vehicle_label || '–')}</div>
                  ${note ? `<div style="font-size:10px; margin-top:2px; color:${noteTone}; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(note)}</div>` : ''}${(opp.beta_hedge && opp.beta_hedge.active) ? `\n                  <div style="margin-top:3px;"><span class="pill" style="font-size:9px; padding:1px 5px; font-weight:800; color:#c084fc; background:rgba(168,85,247,0.14); border:1px solid rgba(168,85,247,0.45);" title="${esc(opp.beta_hedge.note || '')}">🛡️ Hedge: ${esc(opp.beta_hedge.hedge_ticker || 'QQQ')} Put Spread (1:1)</span></div>` : ''}
                </td>

                <td class="sticky-right" style="padding:8px 10px; text-align:right; white-space:nowrap;" onclick="event.stopPropagation();">
                  ${canTake
                    ? `<button class="btn" style="font-size:12px; padding:4px 8px; font-weight:800; background:linear-gradient(135deg, #059669 0%, #10b981 100%); color:white;" title="${esc(takeTitle)}" onclick="event.stopPropagation(); AppDesk.openActionablePosition(${jsStr(sym)}, ${jsStr(opp.side || '')}, ${Number(opp.entry_low || opp.spot_price || 0)}, ${Number(opp.tactical_stop || 0)}, ${Number(opp.target_1 || 0)}, ${jsStr(opp.vehicle_label || 'Equity')})">🚀</button>`
                    : `<button class="btn secondary" disabled style="font-size:12px; padding:4px 8px; opacity:0.4; cursor:not-allowed;" title="${esc(takeTitle)}">🔒</button>`
                  }
                  <button class="btn secondary" style="font-size:12px; padding:4px 8px; color:var(--blue);" title="Ask Rev about ${esc(sym)}" onclick="event.stopPropagation(); if(window.AppChat) AppChat.openChatWithPrompt(${jsStr(chatPrompt)}, ${jsStr(sym)})">
                    💬
                  </button>
                  <button class="btn secondary" style="font-size:12px; padding:4px 8px;" title="${opp.needs_deep_research ? 'Dispatch into deep research' : 'Re-run deep research'}" onclick="event.stopPropagation(); AppDesk.triggerDeep(${jsStr(sym)}, this)">
                    🔬
                  </button>
                  <a href="https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=D" target="_blank" class="btn secondary" style="font-size:12px; padding:4px 8px; text-decoration:none; display:inline-flex;" title="Open ${esc(sym)} in TradingView" onclick="event.stopPropagation();">
                    📈
                  </a>
                </td>
              </tr>
            `;
          });
        }

        html += `</tbody></table></div></div>`;
      }

      // =========================================================================
      // 3. SUBTAB: ACTIONABLE ALERTS STREAM (TRADINGVIEW & SCREENERS)
      // =========================================================================
      else if (activeTab === 'alerts') {
        html += `
        <div class="station-card" style="padding:16px 20px;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:14px;">
            <div>
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:18px;">🚨</span>
                <span style="font-size:14px; font-weight:900; color:var(--text-main); letter-spacing:0.5px;">
                  REAL-TIME ACTIONABLE ALERTS COCKPIT
                </span>
                <span class="pill cyan" style="font-weight:800; font-size:10px;">${actionableAlerts.length} Active Triggers</span>
              </div>
              <div style="font-size:11px; color:var(--text-muted); margin-top:3px;">
                Live-filtered alerts with proximity to entry, measured risk/reward, and 1-click execution.
              </div>
            </div>

            <div style="display:flex; gap:8px; align-items:center;">
              <button class="btn secondary" style="font-size:11px; padding:4px 10px;" onclick="AppAlerts.checkGmailNow()">
                📥 Check Gmail (TV Alerts)
              </button>
              <button class="btn secondary" style="font-size:11px; padding:4px 10px;" onclick="App.switchDesk('alerts')">
                View All Ingested ↗
              </button>
            </div>
          </div>

          <!-- Actionable Alerts Table -->
          <div style="overflow-x:auto;">
            <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px; min-width:850px;">
              <thead>
                <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border);">
                  <th style="padding:8px 10px; text-align:left;">Symbol</th>
                  <th style="padding:8px 10px; text-align:left;">Signal / Action</th>
                  <th style="padding:8px 10px; text-align:center;">State / Proximity</th>
                  <th style="padding:8px 10px; text-align:right;">Trigger Px</th>
                  <th style="padding:8px 10px; text-align:right;">Spot</th>
                  <th style="padding:8px 10px; text-align:right;">Dist %</th>
                  <th style="padding:8px 10px; text-align:right;">Stop</th>
                  <th style="padding:8px 10px; text-align:right;">Target</th>
                  <th style="padding:8px 10px; text-align:right;">R:R</th>
                  <th style="padding:8px 10px; text-align:right;">Actions</th>
                </tr>
              </thead>
              <tbody>
        `;

        if (actionableAlerts.length === 0) {
          html += `<tr><td colspan="10" style="text-align:center; padding:24px; color:var(--text-muted);">No fresh actionable alerts right now. System is polling Gmail &amp; market feeds.</td></tr>`;
        } else {
          actionableAlerts.forEach(a => {
            const sym = a.symbol;
            const side = a.side || 'LONG';
            const sideTone = side === 'LONG' ? 'var(--green)' : 'var(--rose-light)';
            const stateTone = a.in_zone ? 'var(--green)' : (Math.abs(a.dist_pct || 0) <= 1.5 ? 'var(--cyan)' : 'var(--amber)');
            const rrTxt = (a.live_rr || 0) > 0 ? `${a.live_rr.toFixed(1)}:1` : '–';

            html += `
              <tr style="border-bottom:1px solid var(--border);">
                <td style="padding:8px 10px; font-weight:800; color:var(--cyan); cursor:pointer;" onclick="AppSwing.openReportModal('${(a.date || '').substring(0, 10)}', '${sym}', 'local')">
                  ${sym}
                </td>
                <td style="padding:8px 10px;">
                  <span class="badge" style="border-color:${sideTone}; color:${sideTone}; font-weight:800; font-size:10px;">
                    ${a.action} (${a.strategy || 'Daily'})
                  </span>
                </td>
                <td style="padding:8px 10px; text-align:center;">
                  <span class="badge" style="border-color:${stateTone}; color:${stateTone}; font-weight:800; font-size:10px;">
                    ${a.state_label}
                  </span>
                </td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:700;">$${(a.entry_price || 0).toFixed(2)}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono);">$${(a.spot_price || 0).toFixed(2)}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); color:${stateTone}; font-weight:800;">
                  ${a.in_zone ? '🎯 IN ZONE' : (a.dist_pct > 0 ? `+${a.dist_pct}%` : `${a.dist_pct}%`)}
                </td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); color:var(--rose-light);">$${(a.stop_price || 0).toFixed(2)}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); color:var(--green);">$${(a.target_price || 0).toFixed(2)}</td>
                <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:700; color:var(--green);">${rrTxt}</td>
                <td style="padding:8px 10px; text-align:right;">
                  <div style="display:inline-flex; gap:4px;">
                    <button class="btn" style="font-size:10px; padding:3px 8px; font-weight:800;" onclick="AppDesk.openActionablePosition('${sym}', '${side}', ${a.entry_price || 0}, ${a.stop_price || 0}, ${a.target_price || 0}, 'Alert Execution', '${(a.setup || 'Alert Trigger').replace(/'/g, '')}')">
                      🚀 Take
                    </button>
                    <button class="btn secondary" style="font-size:10px; padding:3px 8px;" onclick="AppDesk.triggerDeep('${sym}', this)">
                      🔬 Deep
                    </button>
                  </div>
                </td>
              </tr>
            `;
          });
        }

        html += `</tbody></table></div></div>`;
      }

      // =========================================================================
      // 4. SUBTAB: POSITION SURVEILLANCE & EVALUATION FEEDBACK LOOP
      // =========================================================================
      else if (activeTab === 'positions') {
        html += `
        <div style="display:flex; flex-direction:column; gap:16px;">

          <!-- Interactive Research Books vs Market Indexes Chart -->
          <div id="desk-bench-chart"></div>

          <!-- Scorecard KPI Banner -->
          <div class="station-card" style="padding:14px 20px; display:flex; gap:20px; flex-wrap:wrap; align-items:center;">
            <div>
              <div style="font-size:13px; font-weight:900; color:var(--text-main); letter-spacing:0.5px;">
                🏆 PERFORMANCE SCORECARD &amp; FEEDBACK LOOP
              </div>
              <div style="font-size:11px; color:var(--text-muted); margin-top:2px;">
                Audit of trade lifecycle outcomes, discipline grading, and continuous error elimination.
              </div>
            </div>

            <div style="display:flex; gap:14px; flex-wrap:wrap; font-family:var(--font-mono); font-size:11px; margin-left:auto;">
              <div><span style="color:var(--text-muted);">Total Trades:</span> <b>${scorecard.total_trades || 0}</b></div>
              <div><span style="color:var(--text-muted);">Win Rate:</span> <b style="color:var(--green);">${scorecard.win_rate_pct || 0}%</b></div>
              <div><span style="color:var(--text-muted);">Wins/Losses:</span> <b>${scorecard.wins || 0}W / ${scorecard.losses || 0}L</b></div>
              <div><span style="color:var(--text-muted);">Total Realized R:</span> <b style="color:${(scorecard.total_realized_r || 0) >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${(scorecard.total_realized_r || 0) >= 0 ? '+' : ''}${scorecard.total_realized_r || 0}R</b></div>
              <div><span style="color:var(--text-muted);">Profit Factor:</span> <b>${scorecard.profit_factor || 1.0}</b></div>
              <div><span style="color:var(--text-muted);">Expectancy:</span> <b>${scorecard.expectancy || 0.0}R/trade</b></div>
            </div>
          </div>

          <!-- PART A: ACTIVE OPEN POSITIONS SURVEILLANCE -->
          <div class="station-card" style="padding:16px 20px;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; flex-wrap:wrap; gap:10px;">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:16px;">💼</span>
                <span style="font-size:13px; font-weight:800; color:var(--text-main); text-transform:uppercase;">
                  ACTIVE OPEN POSITIONS (${openPositions.length})
                </span>
                <span class="pill green" style="font-size:9.5px;">Live R-Ratcheting Active</span>
              </div>
              <div style="font-size:11px; color:var(--text-muted);">
                Single Source of Truth: data/positions.json + trading_alerts.db
              </div>
            </div>

            <div style="overflow-x:auto;">
              <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px; min-width:850px;">
                <thead>
                  <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border);">
                    <th style="padding:8px 10px; text-align:left;">Ticker</th>
                    <th style="padding:8px 10px; text-align:left;">Side</th>
                    <th style="padding:8px 10px; text-align:right;">Entry</th>
                    <th style="padding:8px 10px; text-align:right;">Spot</th>
                    <th style="padding:8px 10px; text-align:right;">Stop Loss</th>
                    <th style="padding:8px 10px; text-align:right;">Target</th>
                    <th style="padding:8px 10px; text-align:right;">Unrealized R</th>
                    <th style="padding:8px 10px; text-align:right;">P&amp;L ($)</th>
                    <th style="padding:8px 10px; text-align:center;">Scale / Trail State</th>
                    <th style="padding:8px 10px; text-align:right;">Execution Actions</th>
                  </tr>
                </thead>
                <tbody>
          `;

          if (openPositions.length === 0) {
            html += `<tr><td colspan="10" style="text-align:center; padding:20px; color:var(--text-muted);">No open positions currently being tracked. Click "Take Trade" on any actionable opportunity to begin surveillance.</td></tr>`;
          } else {
            openPositions.forEach(p => {
              const sym = p.ticker;
              const side = p.side;
              const sideTone = side === 'LONG' ? 'var(--green)' : 'var(--rose-light)';
              const pnlColor = (p.unrealized_pnl || 0) >= 0 ? 'var(--green)' : 'var(--rose-light)';
              const rColor = (p.unrealized_r || 0) >= 0 ? 'var(--green)' : 'var(--rose-light)';

              html += `
                <tr style="border-bottom:1px solid var(--border);">
                  <td style="padding:8px 10px; font-weight:800; color:var(--cyan); cursor:pointer;" onclick="AppSwing.openReportModal(null, '${sym}', 'plan')">
                    ${sym}
                  </td>
                  <td style="padding:8px 10px;">
                    <span class="badge" style="border-color:${sideTone}; color:${sideTone}; font-weight:800; font-size:10px;">
                      ${side}
                    </span>
                  </td>
                  <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:700;">$${(p.entry_price || 0).toFixed(2)}</td>
                  <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:800;">$${(p.spot_price || 0).toFixed(2)}</td>
                  <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); color:var(--rose-light);">$${(p.stop_loss || 0).toFixed(2)}</td>
                  <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); color:var(--green);">$${(p.target || 0).toFixed(2)}</td>
                  <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:800; color:${rColor};">
                    ${(p.unrealized_r || 0) >= 0 ? '+' : ''}${(p.unrealized_r || 0).toFixed(2)}R
                  </td>
                  <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:800; color:${pnlColor};">
                    ${(p.unrealized_pnl || 0) >= 0 ? '+' : ''}$${(p.unrealized_pnl || 0).toFixed(2)} (${p.pnl_pct || 0}%)
                  </td>
                  <td style="padding:8px 10px; text-align:center;">
                    ${p.scaled_at_t1 
                      ? `<span class="badge" style="border-color:var(--green); color:var(--green); font-size:9.5px; font-weight:800;">🎯 T1 Scaled (BE Locked)</span>`
                      : (p.be_locked ? `<span class="badge" style="border-color:var(--cyan); color:var(--cyan); font-size:9.5px;">🛡️ BE Trailed</span>` : `<span class="badge" style="border-color:var(--border); color:var(--text-muted); font-size:9.5px;">Full Size</span>`)
                    }
                  </td>
                  <td style="padding:8px 10px; text-align:right;">
                    <div style="display:inline-flex; gap:4px;">
                      ${!p.scaled_at_t1 ? `
                        <button class="btn secondary" style="font-size:10px; padding:3px 8px; color:var(--green); font-weight:700;" onclick="AppDesk.managePosition('${sym}', 'SCALE_50', ${p.spot_price || 0})" title="Lock 50% Profit and Ratchet Stop to Breakeven">
                          Scale 50%
                        </button>
                      ` : ''}
                      ${!p.be_locked ? `
                        <button class="btn secondary" style="font-size:10px; padding:3px 8px;" onclick="AppDesk.managePosition('${sym}', 'TRAIL_BE')" title="Ratchet Stop to Breakeven">
                          Trail BE
                        </button>
                      ` : ''}
                      <button class="btn secondary" style="font-size:10px; padding:3px 8px; color:var(--rose-light); font-weight:700;" onclick="AppDesk.managePosition('${sym}', 'CLOSE', ${p.spot_price || 0})" title="Flatten Position">
                        Flatten
                      </button>
                    </div>
                  </td>
                </tr>
              `;
            });
          }

          html += `</tbody></table></div></div>`;

          // PART B: EVALUATED CLOSED POSITIONS & POST-MORTEM FEEDBACK LOOP
          html += `
          <div class="station-card" style="padding:16px 20px;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; flex-wrap:wrap; gap:10px;">
              <div>
                <div style="display:flex; align-items:center; gap:8px;">
                  <span style="font-size:16px;">🔍</span>
                  <span style="font-size:13px; font-weight:900; color:var(--text-main); text-transform:uppercase;">
                    POST-MORTEM EVALUATION FEEDBACK LOOP ("WHAT NEEDS IMPROVING")
                  </span>
                  <span class="pill cyan" style="font-size:9.5px;">${closedPositions.length} Evaluated Trades</span>
                </div>
                <div style="font-size:11px; color:var(--text-muted); margin-top:2px;">
                  Automated execution diagnosis, grade auditing, and persistent lesson retention to eliminate recurring mistakes.
                </div>
              </div>
            </div>

            <div style="display:flex; flex-direction:column; gap:12px;">
          `;

          if (closedPositions.length === 0) {
            html += `<div style="text-align:center; padding:24px; color:var(--text-muted); font-size:12.5px;">No closed trades evaluated yet. As trades exit, automated post-mortem diagnoses will appear here.</div>`;
          } else {
            closedPositions.forEach(c => {
              const tradeId = c.trade_id;
              const sym = c.ticker;
              const outcome = c.outcome || 'SCRATCH';
              const outcomeTone = outcome === 'WIN' ? 'var(--green)' : (outcome === 'LOSS' ? 'var(--rose-light)' : 'var(--amber)');
              const rTone = (c.realized_r || 0) >= 0 ? 'var(--green)' : 'var(--rose-light)';
              const grade = c.execution_grade || c.auto_grade || 'B';

              html += `
                <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:10px; padding:14px 16px; display:flex; flex-direction:column; gap:10px;">
                  
                  <div style="display:flex; justify-content:space-between; align-items:flex-start; flex-wrap:wrap; gap:10px;">
                    <div style="display:flex; align-items:center; gap:10px;">
                      <span style="font-size:16px; font-weight:900; color:var(--cyan); cursor:pointer;" onclick="AppSwing.openReportModal(null, '${sym}', 'plan')">
                        ${sym}
                      </span>
                      <span class="badge" style="border-color:${outcomeTone}; color:${outcomeTone}; font-weight:800; font-size:10px;">
                        ${outcome}
                      </span>
                      <span class="badge" style="border-color:var(--text-main); color:var(--text-main); font-weight:900; font-size:10px;">
                        Grade: ${grade}
                      </span>
                      <span style="font-size:11px; font-family:var(--font-mono); color:var(--text-muted);">
                        Entry: $${(c.entry_price || 0).toFixed(2)} ➔ Exit: $${(c.exit_price || 0).toFixed(2)}
                      </span>
                    </div>

                    <div style="text-align:right; font-family:var(--font-mono);">
                      <span style="font-size:15px; font-weight:900; color:${rTone};">
                        ${(c.realized_r || 0) >= 0 ? '+' : ''}${(c.realized_r || 0).toFixed(2)}R
                      </span>
                      <span style="font-size:10.5px; color:var(--text-muted); margin-left:6px;">(${c.exit_reason})</span>
                    </div>
                  </div>

                  <!-- Automated Diagnostic Box -->
                  <div style="background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:8px 12px; font-size:11px; line-height:1.4; color:var(--text-main);">
                    <b>⚡ Diagnostic:</b> ${c.diagnostic}
                  </div>

                  <!-- Interactive Lesson / Feedback Form -->
                  <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap; background:rgba(0,0,0,0.15); padding:8px 10px; border-radius:6px; border:1px dashed var(--border);">
                    <div style="display:flex; align-items:center; gap:6px;">
                      <span style="font-size:10.5px; font-weight:700; color:var(--text-muted);">Grade:</span>
                      <select id="fb-grade-${tradeId}" style="font-size:11px; padding:2px 6px; background:var(--bg-input); color:var(--text-main); border:1px solid var(--border); border-radius:4px;">
                        <option value="A" ${grade === 'A' ? 'selected' : ''}>A (Disciplined)</option>
                        <option value="B" ${grade === 'B' ? 'selected' : ''}>B (Good)</option>
                        <option value="C" ${grade === 'C' ? 'selected' : ''}>C (Mistake / Chased)</option>
                        <option value="D" ${grade === 'D' ? 'selected' : ''}>D (Rule Breached)</option>
                      </select>
                    </div>

                    <input type="text" id="fb-lesson-${tradeId}" value="${(c.user_lesson || '').replace(/"/g, '&quot;')}" placeholder="What to improve on next trade? (e.g. stop too tight, chased entry...)" style="flex:2; min-width:200px; font-size:11px; padding:4px 8px; background:var(--bg-input); color:var(--text-main); border:1px solid var(--border); border-radius:4px;">

                    <input type="text" id="fb-notes-${tradeId}" value="${(c.user_notes || '').replace(/"/g, '&quot;')}" placeholder="Trader notes..." style="flex:1; min-width:140px; font-size:11px; padding:4px 8px; background:var(--bg-input); color:var(--text-main); border:1px solid var(--border); border-radius:4px;">

                    <button class="btn secondary" id="fb-save-btn-${tradeId}" style="font-size:10.5px; padding:4px 10px; font-weight:700;" onclick="AppDesk.saveFeedbackNotes('${tradeId}', '${sym}')">
                      Save Notes
                    </button>
                  </div>

                </div>
              `;
            });
          }

          html += `</div></div></div>`;
        }

        else if (activeTab === 'coverage') {
          const cov = coverageData || {};
          const capDeferred = cov.deep_cap_deferred || [];
          const watchNoDeep = cov.watch_no_deep || [];

          html += `
          <div style="display:flex; flex-direction:column; gap:16px;">
            <div class="station-card" style="padding:16px 20px;">
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:14px;">
                <div>
                  <div style="display:flex; align-items:center; gap:8px;">
                    <span style="font-size:18px;">🛡️</span>
                    <span style="font-size:14px; font-weight:900; color:var(--text-main); letter-spacing:0.5px;">
                      PIPELINE COVERAGE &amp; DEFERRAL AUDIT
                    </span>
                    <span class="pill cyan" style="font-weight:800; font-size:10px;">${capDeferred.length} Deferred · ${watchNoDeep.length} Stalking</span>
                  </div>
                  <div style="font-size:11px; color:var(--text-muted); margin-top:3px;">
                    Explicit accounting of all pipeline bottlenecks. No setups are silently dropped.
                  </div>
                </div>
              </div>

              <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(130px, 1fr)); gap:10px; margin-bottom:16px;">
                <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 14px; text-align:center;">
                  <div style="font-size:10px; color:var(--text-muted); font-weight:800; text-transform:uppercase;">Total Ingested</div>
                  <div style="font-size:18px; font-weight:900; color:var(--text-main); margin-top:4px;">${cov.alerts || 0}</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 14px; text-align:center;">
                  <div style="font-size:10px; color:var(--text-muted); font-weight:800; text-transform:uppercase;">Local Researched</div>
                  <div style="font-size:18px; font-weight:900; color:var(--cyan); margin-top:4px;">${cov.local_done || 0}</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 14px; text-align:center;">
                  <div style="font-size:10px; color:var(--text-muted); font-weight:800; text-transform:uppercase;">Local PASS</div>
                  <div style="font-size:18px; font-weight:900; color:var(--green); margin-top:4px;">${cov.local_pass || 0}</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 14px; text-align:center;">
                  <div style="font-size:10px; color:var(--text-muted); font-weight:800; text-transform:uppercase;">Deep Completed</div>
                  <div style="font-size:18px; font-weight:900; color:var(--blue-light); margin-top:4px;">${cov.deep_done || 0}</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 14px; text-align:center;">
                  <div style="font-size:10px; color:var(--text-muted); font-weight:800; text-transform:uppercase;">Deep Queued</div>
                  <div style="font-size:18px; font-weight:900; color:var(--amber); margin-top:4px;">${(cov.deep_queued || []).length}</div>
                </div>
              </div>

              <!-- DEEP CAP DEFERRED TABLE -->
              <div style="margin-bottom:20px;">
                <div style="font-size:12.5px; font-weight:800; color:var(--amber); margin-bottom:8px; display:flex; align-items:center; gap:6px;">
                  <span>⏳ DEEP_CAP_DEFERRED (${capDeferred.length})</span>
                  <span style="font-size:10.5px; color:var(--text-muted); font-weight:normal;">– Passed local triage but deferred by daily research cap</span>
                </div>
                ${capDeferred.length === 0 ? `
                  <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:14px; text-align:center; color:var(--text-muted); font-size:11.5px;">
                    No candidates deferred by daily research cap today.
                  </div>
                ` : `
                  <div style="overflow-x:auto; border:1px solid var(--border); border-radius:8px;">
                    <table style="width:100%; border-collapse:collapse; font-size:11.5px;">
                      <thead>
                        <tr style="background:var(--bg-main); text-align:left; color:var(--text-muted);">
                          <th style="padding:8px 12px;">Ticker</th>
                          <th style="padding:8px 12px;">Deferral Reason</th>
                          <th style="padding:8px 12px; text-align:right;">Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        ${capDeferred.map(item => `
                          <tr style="border-top:1px solid var(--border);">
                            <td style="padding:8px 12px; font-weight:900; color:var(--cyan); cursor:pointer;" onclick="AppSwing.openReportModal(null, '${item.ticker}', 'plan')">
                              ${item.ticker}
                            </td>
                            <td style="padding:8px 12px; color:var(--text-main);">
                              ${item.reason || 'Deferred by daily GPU / deep research slot cap'}
                            </td>
                            <td style="padding:8px 12px; text-align:right;">
                              <button class="btn secondary" style="padding:3px 8px; font-size:10px;" onclick="AppDesk.triggerDeep('${item.ticker}', this)" title="Dispatch this deferred candidate into Deep Research">Run Research</button>
                            </td>
                          </tr>
                        `).join('')}
                      </tbody>
                    </table>
                  </div>
                `}
              </div>

              <!-- WATCH NO DEEP TABLE -->
              <div>
                <div style="font-size:12.5px; font-weight:800; color:var(--text-main); margin-bottom:8px; display:flex; align-items:center; gap:6px;">
                  <span>⏳ WATCH_NO_DEEP (${watchNoDeep.length})</span>
                  <span style="font-size:10.5px; color:var(--text-muted); font-weight:normal;">– Free local triage assigned WATCH; stalking trigger levels</span>
                </div>
                ${watchNoDeep.length === 0 ? `
                  <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:14px; text-align:center; color:var(--text-muted); font-size:11.5px;">
                    No candidates stalking in WATCH_NO_DEEP today.
                  </div>
                ` : `
                  <div style="overflow-x:auto; border:1px solid var(--border); border-radius:8px;">
                    <table style="width:100%; border-collapse:collapse; font-size:11.5px;">
                      <thead>
                        <tr style="background:var(--bg-main); text-align:left; color:var(--text-muted);">
                          <th style="padding:8px 12px;">Ticker</th>
                          <th style="padding:8px 12px;">Stalking Reason &amp; Setup Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        ${watchNoDeep.map(item => `
                          <tr style="border-top:1px solid var(--border);">
                            <td style="padding:8px 12px; font-weight:900; color:var(--cyan); cursor:pointer;" onclick="AppSwing.openReportModal(null, '${item.ticker}', 'plan')">
                              ${item.ticker}
                            </td>
                            <td style="padding:8px 12px; color:var(--text-muted);">
                              ${item.reason || 'Awaiting entry zone / price compression trigger'}
                            </td>
                          </tr>
                        `).join('')}
                      </tbody>
                    </table>
                  </div>
                `}
              </div>
            </div>
          </div>
          `;
        }

        else if (activeTab === 'tickets') {
          const esc = (v) => String(v == null ? '' : v).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
          html += `<div style="display:flex; flex-direction:column; gap:12px;">${ticketList.length ? ticketList.map(t => `
            <div class="station-card" style="padding:14px 18px;">
              <div style="display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px;">
                <span style="font-weight:900;">${esc(t.ticker)} · BUY ${esc(t.qty)} ${esc(t.order_type)} @ ${esc(t.limit_price)}</span>
                <span class="pill ${t.levels_source === 'pine' ? 'green' : 'amber'}">${esc(t.lane)} · ${esc(t.levels_source)}</span>
              </div>
              <div style="font-family:var(--font-mono); font-size:11px; margin-top:6px;">
                Chase cap ${esc(t.max_chase_price)} · Stop ${esc(t.stop)} · T1 ${esc(t.target_1)}${t.target_2 ? ' · T2 ' + esc(t.target_2) : ''} · R:R ${esc(t.rr_at_limit)} · Risk $${esc(t.risk_usd)}
              </div>
              ${t.layers && t.layers.tranches && t.layers.tranches.length ? `<div style="font-family:var(--font-mono); font-size:11px; margin-top:4px;">🪜 ${t.layers.tranches.map(x => x.type === 'MARKET' ? `${esc(x.shares)} now (cap ${esc(x.limit_cap)})` : `${esc(x.shares)} @ ${esc(x.price)}`).join(' + ')} · avg if all fill ${esc(t.layers.avg_price_if_all_fill)} · ${esc(t.layers.why)}</div>` : ''}
              <div style="font-size:11px; margin-top:4px;">Good til ${esc(t.good_til)} · Cancel if ${esc(t.cancel_if)}${t.earnings_stance ? ' · Earnings ' + esc(t.earnings_stance) : ''}</div>
              ${t.bounce_target ? `<div style="font-size:11px; margin-top:4px;">${esc(t.play)}: bounce to ${esc(t.bounce_target)} by ${esc(t.exit_by)} (${esc(t.horizon_bars)} bars)</div>` : ''}
              ${t.option_alternative && t.option_alternative.cost_usd ? `<div style="font-size:11px; margin-top:4px;">Option: ${esc(t.option_alternative.structure)} ${esc(t.option_alternative.expiration)} ${esc(t.option_alternative.long_strike)}${t.option_alternative.short_strike ? '/' + esc(t.option_alternative.short_strike) : ''} @ ${esc(t.option_alternative.mid_debit != null ? t.option_alternative.mid_debit : 'credit ' + t.option_alternative.mid_credit)} (max loss $${esc(t.option_alternative.cost_usd)}, BE ${esc(t.option_alternative.breakeven)}, R@T1 ${esc(t.option_alternative.r_at_t1)})</div>` : (t.option_dropped ? `<div style="font-size:11px; margin-top:4px; color:#999;">Option dropped: ${esc(t.option_dropped)}</div>` : '')}
            </div>`).join('') : '<div class="station-card" style="padding:16px;">No open tickets.</div>'}</div>`;
        }

        else if (activeTab === 'missed_moves') {
          const mm = missedMovesData || {};
          const missedList = mm.missed_moves || [];
          const rollup = mm.weekly_rollup || {};

          html += `
          <div style="display:flex; flex-direction:column; gap:16px;">
            <div class="station-card" style="padding:16px 20px;">
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:14px;">
                <div>
                  <div style="display:flex; align-items:center; gap:8px;">
                    <span style="font-size:18px;">📉</span>
                    <span style="font-size:14px; font-weight:900; color:var(--text-main); letter-spacing:0.5px;">
                      MISSED-MOVE SCORECARD &amp; ROOT CAUSE ROLLUP
                    </span>
                    <span class="pill amber" style="font-weight:800; font-size:10px;">${missedList.length} Moves Analyzed</span>
                  </div>
                  <div style="font-size:11px; color:var(--text-muted); margin-top:3px;">
                    Tuning signal to eliminate history-writing: tracks universe names up ≥8% in 5 sessions joined to our last verdict and failure mode.
                  </div>
                </div>
              </div>

              <!-- Weekly Rollup Strip -->
              <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(130px, 1fr)); gap:10px; margin-bottom:18px;">
                <div style="background:var(--bg-main); border:1px solid rgba(239,68,68,0.3); border-radius:8px; padding:10px 14px;">
                  <div style="font-size:10px; color:var(--rose-light); font-weight:800; text-transform:uppercase;">🕒 Stale Data</div>
                  <div style="font-size:18px; font-weight:900; color:var(--rose-light); margin-top:4px;">${rollup.stale_data || 0}</div>
                  <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">Old bar / frozen spot</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid rgba(245,158,11,0.3); border-radius:8px; padding:10px 14px;">
                  <div style="font-size:10px; color:var(--amber); font-weight:800; text-transform:uppercase;">🏃 Chased / Breakout</div>
                  <div style="font-size:18px; font-weight:900; color:var(--amber); margin-top:4px;">${rollup.chased || 0}</div>
                  <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">Above zone / extended</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid rgba(139,92,246,0.3); border-radius:8px; padding:10px 14px;">
                  <div style="font-size:10px; color:var(--purple-light); font-weight:800; text-transform:uppercase;">🚫 Filtered (No-PB)</div>
                  <div style="font-size:18px; font-weight:900; color:var(--purple-light); margin-top:4px;">${rollup['no-PB'] || 0}</div>
                  <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">Filtered before research</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid rgba(6,182,212,0.3); border-radius:8px; padding:10px 14px;">
                  <div style="font-size:10px; color:var(--cyan); font-weight:800; text-transform:uppercase;">🛑 Cap Deferred</div>
                  <div style="font-size:18px; font-weight:900; color:var(--cyan); margin-top:4px;">${rollup.cap || 0}</div>
                  <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">Passed but cap reached</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid rgba(16,185,129,0.3); border-radius:8px; padding:10px 14px;">
                  <div style="font-size:10px; color:var(--green); font-weight:800; text-transform:uppercase;">⏳ No Setup / Watch</div>
                  <div style="font-size:18px; font-weight:900; color:var(--green); margin-top:4px;">${rollup.no_setup || 0}</div>
                  <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">Held in shadow watch</div>
                </div>
                <div style="background:var(--bg-main); border:1px solid var(--border); border-radius:8px; padding:10px 14px;">
                  <div style="font-size:10px; color:var(--text-muted); font-weight:800; text-transform:uppercase;">⚠️ No Levels / Other</div>
                  <div style="font-size:18px; font-weight:900; color:var(--text-main); margin-top:4px;">${(rollup.no_levels || 0) + (rollup.other || 0)}</div>
                  <div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">Degenerate / uncaught</div>
                </div>
              </div>

              <!-- MISSED MOVES TABLE -->
              <div style="overflow-x:auto; border:1px solid var(--border); border-radius:8px;">
                <table style="width:100%; border-collapse:collapse; font-size:11.5px;">
                  <thead>
                    <tr style="background:var(--bg-main); text-align:left; color:var(--text-muted);">
                      <th style="padding:10px 12px;">Ticker</th>
                      <th style="padding:10px 12px;">5-Day Move</th>
                      <th style="padding:10px 12px;">Dossier Spot</th>
                      <th style="padding:10px 12px;">Live Spot</th>
                      <th style="padding:10px 12px;">Last Verdict</th>
                      <th style="padding:10px 12px;">Lane</th>
                      <th style="padding:10px 12px;">Root Cause Diagnosis</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${missedList.map(item => `
                      <tr style="border-top:1px solid var(--border);">
                        <td style="padding:10px 12px; font-weight:900; color:var(--cyan); cursor:pointer;" onclick="AppSwing.openReportModal(null, '${item.ticker}', 'plan')">
                          ${item.ticker}
                          ${item.is_backfill ? `<span class="badge amber" style="font-size:9px; padding:1px 5px; margin-left:6px; font-weight:800;">BACKFILL</span>` : `<span class="badge cyan" style="font-size:9px; padding:1px 5px; margin-left:6px; font-weight:800;">LIVE</span>`}
                        </td>
                        <td style="padding:10px 12px; font-weight:900; color:var(--green);">
                          +${item.move_pct}%
                        </td>
                        <td style="padding:10px 12px; font-family:var(--font-mono);">
                          $${item.dossier_spot}
                        </td>
                        <td style="padding:10px 12px; font-family:var(--font-mono); font-weight:800; color:var(--text-main);">
                          $${item.live_spot}
                        </td>
                        <td style="padding:10px 12px;">
                          <span class="badge ${item.last_verdict === 'PASS' ? 'green' : (item.last_verdict === 'CUT' ? 'red' : 'amber')}">
                            ${item.last_verdict}
                          </span>
                        </td>
                        <td style="padding:10px 12px; font-family:var(--font-mono); font-size:10.5px;">
                          ${item.lane || '–'}
                        </td>
                        <td style="padding:10px 12px;">
                          <div style="font-weight:800; color:${item.root_cause_reason === 'stale_data' ? 'var(--rose-light)' : 'var(--amber)'};">
                            ${item.root_cause_reason}
                          </div>
                          <div style="font-size:10px; color:var(--text-muted); margin-top:2px;">
                            ${item.details || item.cut_reason || ''}
                          </div>
                        </td>
                      </tr>
                    `).join('')}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
          `;
        }

        else if (activeTab === 'briefing') {
          html += this.renderMorningBriefing(briefingData);
        }

        html += `</div>`;
        this._renderFull(html);

      } catch (err) {
        console.error('Failed loading Today desk:', err);
        const cont = document.getElementById('today-content-container');
        if (cont && !silent) {
          if (this._lastTodayData && !this._lastTodayData.error) {
            console.warn('Today desk refresh failed, retaining current data:', err);
          } else {
            cont.innerHTML = `
              <div class="station-card" style="padding:28px; text-align:center; max-width:640px; margin:40px auto; border:1px solid rgba(239,68,68,0.3);">
                <div style="font-size:24px; margin-bottom:10px;">⚠️</div>
                <div style="font-size:14px; font-weight:800; color:var(--rose-light); margin-bottom:6px;">
                  Failed to load Today desk
                </div>
                <div style="font-size:11.5px; color:var(--text-muted); font-family:var(--font-mono); margin-bottom:16px; word-break:break-all;">
                  ${err.message || err}
                </div>
                <button class="btn primary" onclick="AppDesk.loadToday(false)" style="padding:6px 16px; font-size:12px; font-weight:700;">
                  🔄 Retry Connection
                </button>
              </div>
            `;
          }
        }
      } finally {
        this._isPollingToday = false;
        this._pollingStartedAt = 0;
      }
    },


  async loadJournal(page = 1) {
    try {
      const statusFilter = document.getElementById('journal-filter-status') ? document.getElementById('journal-filter-status').value : '';
      const laneFilter = document.getElementById('journal-filter-lane') ? document.getElementById('journal-filter-lane').value : '';
      const tickerFilter = document.getElementById('journal-filter-ticker') ? document.getElementById('journal-filter-ticker').value.trim() : '';
      const includeRejected = document.getElementById('journal-filter-rejected') ? (document.getElementById('journal-filter-rejected').checked ? 1 : 0) : 0;

      const query = new URLSearchParams({ page: String(page), include_rejected: String(includeRejected) });
      if (statusFilter) query.set('status', statusFilter);
      if (laneFilter) query.set('lane', laneFilter);
      if (tickerFilter) query.set('ticker', tickerFilter.toUpperCase());

      const data = await window.AppApi.request(`/api/desk/journal?${query.toString()}`);

      const summary = data.summary || {};

      let html = `<div style="display:flex; flex-direction:column; gap:16px;">`;

      // Summary strip
      html += `<div class="station-card" style="padding:12px 18px; display:flex; gap:20px; flex-wrap:wrap; align-items:center;">
        <h3 style="margin:0; margin-right:auto;"><span style="margin-right:8px;">📖</span>Journal</h3>
        <div style="display:flex; gap:12px; flex-wrap:wrap; font-size:11px; font-family:var(--font-mono); font-weight:700;">
          <div><span style="color:var(--text-muted);">Total</span> <b>${summary.total || 0}</b></div>
          <div><span style="color:var(--text-muted);">Closed</span> <b>${summary.closed || 0}</b></div>
          <div><span style="color:var(--text-muted);">Wins</span> <b style="color:var(--green);">${summary.wins || 0}</b></div>
          <div><span style="color:var(--text-muted);">Win</span> <b>${summary.win_pct ? summary.win_pct.toFixed(1) : 0}%</b></div>
          <div><span style="color:var(--text-muted);">Sum R</span> <b style="color:${summary.sum_r && summary.sum_r >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${summary.sum_r !== undefined && summary.sum_r !== null ? ((summary.sum_r >= 0 ? '+' : '') + summary.sum_r.toFixed(2)) : '0.00'}</b></div>
        </div>
      </div>`;

      // Filter bar
      html += `<div class="station-card" style="display:flex; gap:10px; align-items:center; flex-wrap:wrap; padding:10px 18px;">
        <select id="journal-filter-status" onchange="AppDesk.loadJournal()" style="padding:4px 8px; font-size:12px; background:var(--bg-surface); color:var(--text-main); border:1px solid var(--border); border-radius:6px;">
          <option value="">All Statuses</option>
          <option value="OPEN" ${statusFilter === 'OPEN' ? 'selected' : ''}>Open</option>
          <option value="FILLED" ${statusFilter === 'FILLED' ? 'selected' : ''}>Filled</option>
          <option value="CLOSED" ${statusFilter === 'CLOSED' ? 'selected' : ''}>Closed</option>
          <option value="EXPIRED" ${statusFilter === 'EXPIRED' ? 'selected' : ''}>Expired</option>
          <option value="REJECTED" ${statusFilter === 'REJECTED' ? 'selected' : ''}>Rejected</option>
        </select>
        <select id="journal-filter-lane" onchange="AppDesk.loadJournal()" style="padding:4px 8px; font-size:12px; background:var(--bg-surface); color:var(--text-main); border:1px solid var(--border); border-radius:6px;">
          <option value="">All Lanes</option>
          <option value="RR_SETUP" ${laneFilter === 'RR_SETUP' ? 'selected' : ''}>RR_SETUP</option>
          <option value="CODE20" ${laneFilter === 'CODE20' ? 'selected' : ''}>CODE20</option>
          <option value="OVERSOLD" ${laneFilter === 'OVERSOLD' ? 'selected' : ''}>OVERSOLD</option>
          <option value="RSI2" ${laneFilter === 'RSI2' ? 'selected' : ''}>RSI2</option>
          <option value="UNLANED" ${laneFilter === 'UNLANED' ? 'selected' : ''}>UNLANED</option>
        </select>
        <input type="text" id="journal-filter-ticker" value="${tickerFilter}" placeholder="Ticker..." onkeydown="if(event.key==='Enter') AppDesk.loadJournal()" onblur="AppDesk.loadJournal()" style="padding:4px 8px; font-size:12px; background:var(--bg-surface); color:var(--text-main); border:1px solid var(--border); border-radius:6px; width:90px; text-transform:uppercase;">
        <label style="font-size:12px; display:flex; align-items:center; gap:4px; cursor:pointer;">
          <input type="checkbox" id="journal-filter-rejected" onchange="AppDesk.loadJournal()" ${includeRejected ? 'checked' : ''}> Include Rejected
        </label>
        <div style="margin-left:auto; display:flex; gap:6px;">
          <button class="btn secondary" onclick="AppDesk.loadJournal(${page - 1})" ${page <= 1 ? 'disabled' : ''} style="font-size:11px; padding:4px 10px;">Prev</button>
          <span style="font-size:11px; color:var(--text-muted); align-self:center;">Page ${page}</span>
          <button class="btn secondary" onclick="AppDesk.loadJournal(${page + 1})" ${data.items && data.items.length < 50 ? 'disabled' : ''} style="font-size:11px; padding:4px 10px;">Next</button>
        </div>
      </div>`;

      // Table
      html += `<div class="station-card" style="padding:0; overflow-x:auto;">
        <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px; min-width:960px;">
          <thead>
            <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border);">
              <th style="width:24px; padding:8px; text-align:center;"></th>
              <th style="padding:8px; text-align:left;">Date</th>
              <th style="padding:8px; text-align:left;">Ticker</th>
              <th style="padding:8px; text-align:left;">Lane</th>
              <th style="padding:8px; text-align:center;">Status</th>
              <th style="padding:8px; text-align:left;">Entry</th>
              <th style="padding:8px; text-align:right;">Stop</th>
              <th style="padding:8px; text-align:right;">T1</th>
              <th style="padding:8px; text-align:right;">Fill</th>
              <th style="padding:8px; text-align:right;">Exit</th>
              <th style="padding:8px; text-align:right;">R</th>
              <th style="padding:8px; text-align:right;">Bars</th>
              <th style="padding:8px; text-align:left;">Exit reason</th>
            </tr>
          </thead>
          <tbody>`;

      if (!data.items || data.items.length === 0) {
        html += `<tr><td colspan="13" style="text-align:center; padding:16px; color:var(--text-muted);">No journal entries found.</td></tr>`;
      } else {
        data.items.forEach(r => {
          const derivedStatus = r.derived_status || 'OPEN';
          const sym = (r.ticker || '').toUpperCase();
          const dateStr = r.date ? r.date.substring(0, 10) : '–';

          let statusBadge;
          if (derivedStatus === 'IN_TRADE') statusBadge = this.pill('IN_TRADE', 'info');
          else if (derivedStatus === 'IN_ZONE') statusBadge = this.pill('IN_ZONE', 'info');
          else if (derivedStatus === 'FILLED') statusBadge = this.pill('FILLED', 'info');
          else if (derivedStatus === 'CLOSED') statusBadge = this.pill('CLOSED', 'neutral');
          else if (derivedStatus === 'EXPIRED') statusBadge = this.pill('EXPIRED', 'warn');
          else if (derivedStatus === 'REJECTED') statusBadge = this.pill('REJECTED', 'bad');
          else statusBadge = this.pill(derivedStatus, 'neutral');

          const isRejected = derivedStatus === 'REJECTED';
          const rowStyle = isRejected ? 'color:var(--text-muted);' : '';

          const planEntry = r.plan_entry || '–';
          const planStop = r.plan_stop || '–';
          const planT1 = r.plan_t1 || '–';
          const fillPx = r.fill_price !== null && r.fill_price !== undefined ? parseFloat(r.fill_price).toFixed(2) : '–';
          const exitPx = r.exit_price !== null && r.exit_price !== undefined ? parseFloat(r.exit_price).toFixed(2) : '–';
          const rNet = (derivedStatus === 'CLOSED' && r.r_net !== null && r.r_net !== undefined) ? parseFloat(r.r_net).toFixed(2) : '–';
          const rNetColor = rNet !== '–' && parseFloat(rNet) > 0 ? 'color:var(--green);' : rNet !== '–' && parseFloat(rNet) < 0 ? 'color:var(--rose-light);' : '';

          const drawerId = `journal-drawer-${r.id}`;
          const iconId = `journal-icon-${r.id}`;

          html += `<tr style="border-bottom:1px solid var(--border); cursor:pointer; ${rowStyle}" onclick="AppDesk.toggleRowDrawer('${drawerId}', '${iconId}')">
            <td style="padding:8px; text-align:center; color:var(--text-muted); font-size:10px;"><span id="${iconId}">▶</span></td>
            <td style="padding:8px; white-space:nowrap;">${dateStr}</td>
            <td style="padding:8px; font-weight:700; white-space:nowrap;"><a href="javascript:void(0)" onclick="event.stopPropagation(); AppSwing.openReportModal('${dateStr}', '${sym}')">${sym}</a></td>
            <td style="padding:8px; white-space:nowrap;">${this.fmt(r.lane, '–')}${pbBadge(r.pb_funnel)}</td>
            <td style="padding:8px; text-align:center; white-space:nowrap;">${statusBadge}</td>
            <td style="padding:8px; font-family:var(--font-mono); font-size:11px; white-space:nowrap;">${planEntry}</td>
            <td style="padding:8px; text-align:right; color:var(--rose-light); font-family:var(--font-mono); white-space:nowrap;">${planStop}</td>
            <td style="padding:8px; text-align:right; color:var(--green); font-family:var(--font-mono); white-space:nowrap;">${planT1}</td>
            <td style="padding:8px; text-align:right; font-family:var(--font-mono); white-space:nowrap;">${fillPx}</td>
            <td style="padding:8px; text-align:right; font-family:var(--font-mono); white-space:nowrap;">${exitPx}</td>
            <td style="padding:8px; text-align:right; font-weight:700; font-family:var(--font-mono); white-space:nowrap; ${rNetColor}">${rNet}</td>
            <td style="padding:8px; text-align:right; white-space:nowrap;">${r.bars_held !== null && r.bars_held !== undefined ? r.bars_held : '–'}</td>
            <td style="padding:8px; font-size:11px; max-width:220px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${isRejected ? (r.exit_reason || '').replace(/"/g, '&quot;') : ''}">${isRejected ? (r.exit_reason || '–').substring(0, 40) : (r.exit_reason || '–')}${isRejected && r.exit_reason && r.exit_reason.length > 40 ? '...' : ''}</td>
          </tr>`;
          html += `<tr id="${drawerId}" style="display:none; background:var(--bg-main);">
            <td colspan="13" style="padding:16px;">
              <div style="display:flex; gap:20px; flex-wrap:wrap;">
                <div style="flex:1; min-width:240px;">
                  <h4 style="margin-top:0; color:var(--text-muted); font-size:11px; text-transform:uppercase; letter-spacing:0.5px;">Plan vs Outcome</h4>
                  <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; font-size:11px;">
                    <div><b>Entry Plan:</b> ${planEntry}</div>
                    <div><b>Fill:</b> ${fillPx}</div>
                    <div><b>Stop Plan:</b> <span style="color:var(--rose-light);">${planStop}</span></div>
                    <div><b>Exit:</b> ${exitPx}</div>
                    <div><b>T1 Plan:</b> <span style="color:var(--green);">${planT1}</span></div>
                    <div><b>MAE R:</b> ${r.mae_r !== null && r.mae_r !== undefined ? parseFloat(r.mae_r).toFixed(2) : '–'}</div>
                  </div>
                  ${!isRejected ? `
                  <div style="margin-top:12px;">
                    <b>Notes:</b>
                    <textarea id="journal-notes-${r.id}" style="width:100%; padding:8px; border:1px solid var(--border); border-radius:4px; margin-top:4px; font-size:11px; min-height:80px; resize:vertical; background:var(--bg-surface); color:var(--text-main);">${r.notes || ''}</textarea>
                    <button class="btn secondary" onclick="AppDesk.saveJournalNotes(${r.id})" style="margin-top:6px; font-size:10px; padding:4px 12px;">Save</button>
                  </div>` : `
                  <div style="margin-top:12px;">
                    <b>Rejection Reason:</b>
                    <div style="margin-top:4px; font-size:11px; color:var(--rose-light); background:var(--bg-surface); padding:8px; border:1px solid var(--border); border-radius:4px;">${r.exit_reason || 'Level gate rejected'}</div>
                  </div>`}
                </div>
                <div style="flex:1; min-width:240px;">
                  <h4 style="margin-top:0; color:var(--text-muted); font-size:11px; text-transform:uppercase; letter-spacing:0.5px;">Chart Snapshot</h4>
                  <img loading="lazy" src="/api/charts/${dateStr}/${sym}/90d" style="width:100%; border-radius:4px; border:1px solid var(--border); max-height:300px; object-fit:contain;" onerror="this.style.display='none'">
                </div>
              </div>
            </td>
          </tr>`;
        });
      }
      html += `</tbody></table></div></div>`;

      const cont = document.getElementById('journal-content-container');
      if (cont) cont.innerHTML = html;

    } catch (err) {
      console.error(err);
      const cont = document.getElementById('journal-content-container');
      if (cont) cont.innerHTML = `<div style="color:var(--rose-light);">Failed to load Journal: ${err}</div>`;
    }
  },

  async saveJournalNotes(id) {
    const textarea = document.getElementById(`journal-notes-${id}`);
    if (!textarea) return;
    const notes = textarea.value;
    try {
      await window.AppApi.request(`/api/desk/journal/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ notes })
      });
      textarea.style.borderColor = 'var(--green)';
      setTimeout(() => { textarea.style.borderColor = ''; }, 1000);
    } catch (err) {
      textarea.style.borderColor = 'var(--rose-light)';
      alert("Failed to update notes: " + err);
    }
  },

  async loadRuleLab() {
    const cont = document.getElementById('rulelab-content-container');
    if (!cont) return;
    try {
      const d = await window.AppApi.request('/api/desk/rule-lab');
      const fmt = (v, p = 3, sign = true) => (v === null || v === undefined) ? '–' : `${sign && v >= 0 ? '+' : ''}${Number(v).toFixed(p)}`;
      const tone = { PROMOTE_READY: 'var(--blue)', PROMOTED: 'var(--text-main)', FROZEN: 'var(--amber)', RETIRED: 'var(--text-muted)', REJECTED: 'var(--text-muted)' };
      const g = d.gates || {};
      const run = d.last_run || {};
      let html = `<div class="station-card" style="padding:12px 18px; font-size:12px; line-height:1.6;">
        <div style="font-weight:800; font-size:13px; text-transform:uppercase; letter-spacing:0.5px; color:var(--text-muted);">Rule Lab · ZONE_RR conditions</div>
        <div>Mined in-sample, auto-frozen if they pass, judged only on bars after the freeze. Promotion needs your approval (<code>rule_lab.py approve ID</code>).</div>
        <div style="color:var(--text-muted);">Gate: n ≥ ${g.min_n || '–'}, lift ≥ ${g.min_lift || '–'}R, all 4 eras + both ticker halves, median agrees · forward n ≥ ${g.forward_min_n || '–'} · ${d.tested_count || 0} specs tested to date${run.date ? ` · last mine ${run.date} on ${run.corpus} (${run.passed}/${run.tested} passed)` : ''}</div>
      </div>`;
      if ((d.live_lanes || []).length) {
        html += `<div class="station-card" style="padding:10px 18px; display:flex; gap:20px; flex-wrap:wrap; font-size:11px; font-family:var(--font-mono); font-weight:700;">`;
        d.live_lanes.forEach(l => {
          const c = l.health === 'REVIEW' ? 'var(--rose-light)' : (l.health === 'OK' ? 'var(--blue)' : 'var(--text-muted)');
          html += `<div>${l.lane} <span style="color:${c};">${l.health}</span> <span style="color:var(--text-muted);">recent n=${l.n_recent} R_rel ${fmt(l.R_rel_recent)}</span></div>`;
        });
        html += `</div>`;
      }
      html += `<div class="station-card" style="overflow-x:auto;"><table class="data-table" style="width:100%; font-size:11.5px;"><thead><tr>
        <th>ID</th><th>Status</th><th>Rule</th><th>Frozen</th><th>IS n</th><th>IS lift</th><th>IS win%</th><th>Fwd n</th><th>Fwd lift</th><th>Fwd R_rel</th><th>Fwd breadth</th></tr></thead><tbody>`;
      if (!(d.rules || []).length) {
        html += `<tr><td colspan="11" style="text-align:center; padding:16px; color:var(--text-muted);">No rules yet. Run <code>rule_lab.py mine</code>.</td></tr>`;
      }
      (d.rules || []).forEach(r => {
        const is = r.in_sample || {};
        const f = r.forward || {};
        const dim = r.status === 'RETIRED' || r.status === 'REJECTED' ? 'opacity:0.55;' : '';
        html += `<tr style="${dim}">
          <td style="font-family:var(--font-mono);">${r.id}</td>
          <td style="font-weight:800; color:${tone[r.status] || 'var(--text-main)'};">${r.status}</td>
          <td>${r.rule}</td><td>${r.frozen_date || '–'}</td>
          <td>${is.n ?? '–'}</td><td>${fmt(is.lift)}</td><td>${fmt(is.win_pct, 1, false)}</td>
          <td>${f.n ?? 0}${f.n_logged ? ` / ${f.n_logged}` : ''}</td><td>${fmt(f.lift)}</td><td>${fmt(f.R_rel)}</td><td>${f.breadth_pct != null ? fmt(f.breadth_pct, 0, false) + '%' : '–'}</td>
        </tr>`;
      });
      html += `</tbody></table></div>`;
      if (d.generated) html += `<div style="font-size:10.5px; color:var(--text-muted);">Exported ${d.generated}. Forward numbers are unreadable below n=${g.forward_min_n || 200}.</div>`;
      cont.innerHTML = html;
    } catch (err) {
      cont.innerHTML = `<div style="color:var(--rose-light);">Failed to load Rule Lab: ${err}</div>`;
    }
  },

  async loadRecord(scope) {
    try {
      if (scope) this._activeRecordScope = scope;
      const activeScope = this._activeRecordScope || 'gated';

      const data = await window.AppApi.request(`/api/desk/record?scope=${activeScope}`, { timeoutMs: 25000 });

      const totalScored = data.total_scored || 0;
      const firstEta = data.first_score_eta || null;

      let html = `<div style="display:flex; flex-direction:column; gap:20px;">`;

      // Scope toggle
      html += `<div class="station-card" style="display:flex; align-items:center; gap:12px; padding:10px 18px;">
        <div style="font-weight:800; font-size:13px; text-transform:uppercase; letter-spacing:0.5px; color:var(--text-muted);">RECORD</div>
        <div style="display:flex; gap:6px; margin-left:auto;">
          <button id="record-btn-gated" class="btn secondary" style="font-size:11px; padding:4px 12px; ${activeScope === 'gated' ? 'background:var(--text-main); color:var(--bg-surface); border-color:var(--text-main);' : ''}" onclick="AppDesk.loadRecord('gated')">Gated (Default)</button>
          <button id="record-btn-all" class="btn secondary" style="font-size:11px; padding:4px 12px; ${activeScope === 'all' ? 'background:var(--text-main); color:var(--bg-surface); border-color:var(--text-main);' : ''}" onclick="AppDesk.loadRecord('all')">All History</button>
        </div>
      </div>`;

      // Empty state for gated
      if (activeScope === 'gated' && totalScored === 0) {
        html += `<div class="station-card" style="text-align:center; padding:24px;">
          <div style="font-size:13px; color:var(--text-muted); margin-bottom:8px;">No gated trades scored yet.</div>
          <div style="font-size:12px; color:var(--text-muted);">First results around <b>${firstEta || '–'}</b>.</div>
          <button class="btn secondary" onclick="AppDesk.loadRecord('all')" style="margin-top:12px; font-size:11px; padding:6px 14px;">Show all history</button>
        </div>`;
      } else {
        // KPIs
        const sumR = data.sum_r !== undefined ? ((data.sum_r >= 0 ? '+' : '') + data.sum_r.toFixed(2) + ' R') : '0.00 R';
        const meanR = data.mean_r !== undefined ? data.mean_r.toFixed(2) : '0.00';
        const medianR = data.median_r !== undefined ? data.median_r.toFixed(2) : '0.00';
        const wonCount = data.won_count || 0;
        const lossCount = data.loss_count || 0;

        html += `<div class="station-card" style="padding:12px 18px; display:flex; gap:20px; flex-wrap:wrap; align-items:center;">
          <div style="display:flex; gap:16px; flex-wrap:wrap; font-size:11px; font-family:var(--font-mono); font-weight:700;">
            <div><span style="color:var(--text-muted);">Scored</span> <b>${totalScored}</b></div>
            <div><span style="color:var(--text-muted);">Wins</span> <b style="color:var(--green);">${wonCount}</b></div>
            <div><span style="color:var(--text-muted);">Losses</span> <b>${lossCount}</b></div>
            <div><span style="color:var(--text-muted);">Win</span> <b>${data.win_pct !== undefined ? data.win_pct.toFixed(1) : 0}%</b></div>
            <div><span style="color:var(--text-muted);">Sum R</span> <b style="color:${data.sum_r !== undefined && data.sum_r >= 0 ? 'var(--green)' : 'var(--rose-light)'};">${sumR}</b></div>
            <div><span style="color:var(--text-muted);">Mean</span> <b>${meanR}</b></div>
            <div><span style="color:var(--text-muted);">Median</span> <b>${medianR}</b></div>
            <div><span style="color:var(--text-muted);">Max DD</span> <b style="color:var(--rose-light);" title="Worst peak-to-trough run of the curve, in R">${data.max_drawdown_r !== undefined && data.max_drawdown_r !== null ? '-' + data.max_drawdown_r.toFixed(2) + ' R' : '–'}</b></div>
          </div>
          ${totalScored < 100 ? `<div style="padding:6px 12px; background:var(--bg-subtle); border:1px dashed var(--amber); color:var(--amber); font-size:11px; border-radius:6px; margin-left:auto;">⚠️ n &lt; 100: metrics are not statistically significant</div>` : ''}
        </div>`;

        // Equity curve (SVG polyline with 0 baseline)
        html += `<div class="station-card">
          <h3 style="margin-top:0;"><span style="margin-right:8px;">📈</span>Equity Curve (Cumulative R)</h3>
          <div style="height:200px; width:100%; position:relative; background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:8px 12px;">`;

        if (data.equity_curve && data.equity_curve.length > 1) {
          const ec = data.equity_curve;
          const width = ec.length;
          const maxAbs = Math.max(...ec.map(c => Math.abs(c.cum_r)), 1);
          const yScale = 90 / (maxAbs * 2);
          const zeroY = 100;

          let points = ec.map((c, i) => {
            const x = 12 + (i / (ec.length - 1)) * (ec.length > 1 ? 600 : 0);
            const y = zeroY - c.cum_r * yScale;
            return `${x},${y}`;
          }).join(' ');

          const lastC = ec[ec.length - 1];
          const lastY = zeroY - lastC.cum_r * yScale;
          const lastColor = lastC.cum_r >= 0 ? 'var(--green)' : 'var(--rose-light)';

          // Every point is a trade: native <title> for the hover tooltip, and a click that opens
          // the research dossier behind it, exactly like the Journal rows do. Points without a
          // signal date or ticker stay plain circles.
          const dotTitles = ec.map((c, i) => {
            const x = 12 + (i / (ec.length - 1)) * (ec.length > 1 ? 600 : 0);
            const y = zeroY - c.cum_r * yScale;
            const color = c.r_net >= 0 ? 'var(--green)' : 'var(--rose-light)';
            const tip = `${c.ticker || '?'} · exit ${c.date || '?'} · ${c.r_net >= 0 ? '+' : ''}${c.r_net.toFixed(2)}R · cum ${c.cum_r >= 0 ? '+' : ''}${c.cum_r.toFixed(2)}R`;
            const clickable = c.ticker
              ? ` style="cursor:pointer;" onclick="AppSwing.openReportModal('${c.signal_date || ''}', '${String(c.ticker).replace(/'/g, "\\'")}')"`
              : '';
            return `<circle cx="${x}" cy="${y}" r="3" fill="${color}"${clickable}><title>${tip}</title></circle>`;
          }).join('');

          html += `<svg viewBox="0 0 624 110" preserveAspectRatio="none" style="width:100%; height:100%; display:block;">
            <line x1="0" y1="${zeroY}" x2="624" y2="${zeroY}" stroke="var(--border)" stroke-width="1"/>
            <polyline points="${points}" fill="none" stroke="var(--blue)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
            ${dotTitles}
            <circle cx="${12 + ((ec.length - 1) / (ec.length - 1)) * 600}" cy="${lastY}" r="3" fill="${lastColor}"/>
          </svg>`;
        } else if (data.equity_curve && data.equity_curve.length === 1) {
          const c = data.equity_curve[0];
          html += `<div style="text-align:center; color:var(--text-muted); padding:20px;">Only ${c.cum_r.toFixed(2)} R — need at least 2 data points for an equity curve.</div>`;
        } else {
          html += `<div style="text-align:center; color:var(--text-muted); padding:20px;">No equity curve data yet.</div>`;
        }
        // The 200px box holds only the SVG; the axis labels and the drill-in hint sit under it.
        html += `</div>`;

        if (data.equity_curve && data.equity_curve.length > 1) {
          const ec = data.equity_curve;
          const firstPt = ec[0];
          const lastPt = ec[ec.length - 1];
          html += `<div style="display:flex; justify-content:space-between; font-size:10px; color:var(--text-muted); font-family:var(--font-mono); margin-top:4px;">
            <span>${firstPt.date || '–'}</span>
            <span>${lastPt.date || '–'}</span>
          </div>
          <div style="font-size:10px; color:var(--text-muted); text-align:right; margin-top:2px;">click any point → research dossier · hover for the trade</div>`;
        }
        html += `</div>`;

        // Lanes table
        const lanes = data.by_lane || {};
        html += `<div class="station-card">
          <h3 style="margin-top:0;"><span style="margin-right:8px;">🛣️</span>Lanes</h3>
          <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px;">
            <thead>
              <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border);">
                <th style="padding:8px; text-align:left;">Lane</th>
                <th style="padding:8px; text-align:right;">N</th>
                <th style="padding:8px; text-align:right;">Wins</th>
                <th style="padding:8px; text-align:right;">Prior Win</th>
                <th style="padding:8px; text-align:right;">Actual Win %</th>
                <th style="padding:8px; text-align:right;">Prior EV</th>
                <th style="padding:8px; text-align:right;">Actual Mean R</th>
                <th style="padding:8px; text-align:right;">Sum R</th>
                <th style="padding:8px; text-align:right;">PB / no PB split</th>
              </tr>
            </thead>
            <tbody>`;

        if (Object.keys(lanes).length === 0) {
          html += `<tr><td colspan="9" style="text-align:center; padding:12px; color:var(--text-muted);">No lane data.</td></tr>`;
        } else {
          for (let lane in lanes) {
            const ld = lanes[lane];
            const wColor = ld.win_rate >= 50 ? 'var(--green)' : 'var(--text-main)';
            const rColor = ld.sum_r !== undefined && ld.sum_r !== null && ld.sum_r >= 0 ? 'var(--green)' : 'var(--text-main)';
            const pWin = ld.prior_win !== undefined && ld.prior_win !== null ? ld.prior_win + '%' : '–';
            const pEv = ld.prior_ev !== undefined && ld.prior_ev !== null ? ld.prior_ev.toFixed(2) + ' R' : '–';
            // PB funnel split. Rows written before the Signal Pack bit existed land in
            // 'pre-PB' and are never folded into a measured half.
            const split = ld.pb_split || {};
            const splitHtml = ['PB', 'no PB', 'pre-PB'].filter(k => split[k] && split[k].total > 0)
              .map(k => {
                const b = split[k];
                return `<span title="${k} — measured, not a prior">${k}: n=${b.total}, ${b.win_rate.toFixed(1)}%, ${b.mean_r >= 0 ? '+' : ''}${b.mean_r.toFixed(2)}R</span>`;
              }).join('<br>') || '–';
            html += `<tr style="border-bottom:1px solid var(--border);">
              <td style="padding:8px; font-weight:700;">${lane}</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono);">${ld.total || 0}</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono);">${ld.wins || 0}</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono); color:var(--text-muted);">${pWin}</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono); color:${wColor};">${ld.win_rate ? ld.win_rate.toFixed(1) : 0}%</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono); color:var(--text-muted);">${pEv}</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono);">${ld.mean_r !== undefined ? ld.mean_r.toFixed(2) : '0.00'}</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono); color:${rColor}; font-weight:700;">${ld.sum_r !== undefined && ld.sum_r !== null ? ((ld.sum_r >= 0 ? '+' : '') + ld.sum_r.toFixed(2)) : '0.00'}</td>
              <td style="padding:8px; text-align:right; font-family:var(--font-mono); color:var(--text-muted); font-size:11px; line-height:1.5;">${splitHtml}</td>
            </tr>`;
          }
        }
        html += `</tbody></table></div>`;
      }

      html += `</div>`;
      const cont = document.getElementById('record-content-container');
      if (cont) cont.innerHTML = html;

    } catch (err) {
      console.error(err);
      const cont = document.getElementById('record-content-container');
      if (cont) {
        cont.innerHTML = `<div style="color:var(--rose-light); padding:16px; text-align:center;">
          <div>Failed to load Record: ${err}</div>
          <div style="font-size:11px; color:var(--text-muted); margin-top:4px;">Check network connection or click below to retry.</div>
          <button class="btn secondary" style="margin-top:10px; font-size:11px; padding:4px 14px;" onclick="AppDesk.loadRecord('${activeScope}')">🔄 Retry</button>
        </div>`;
      }
    }
  }
};
