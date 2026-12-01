/**
 * Swing Stalking Desk Controller
 */
window.AppSwing = {
  _currentTicker: '',

  setTicker(sym) {
    this._currentTicker = sym;
    if (window.AppState) window.AppState.activeTicker = sym;
    const input = document.getElementById('ticker-input');
    if (input) input.value = sym;
    const revInput = document.getElementById('rev-chat-ticker');
    if (revInput) revInput.value = sym;

    document.querySelectorAll('.ticker-pill-btn').forEach(b => {
      b.className = `ticker-pill-btn ${b.innerText === sym ? 'active' : ''}`;
    });
    if (window.AppChat && typeof window.AppChat.updateSidebarFocusBadge === 'function') {
      window.AppChat.updateSidebarFocusBadge(sym);
    }
  },

  onModeSelectChange(val) {
    const tierSelect = document.getElementById('tier-select');
    if (!tierSelect) return;
    if (val === 'lite_only') {
      tierSelect.value = 'LITE';
    } else if (val === 'mid_only') {
      tierSelect.value = 'MID';
    } else if (val === 'deep_full') {
      tierSelect.value = 'FULL';
    }
  },

  onTierSelectChange(val) {
    const modeSelect = document.getElementById('mode-select');
    if (!modeSelect) return;
    if (val === 'CLOUD') {
      // Cloud runs the deep-research phase only; all LLM calls go to the external model.
      modeSelect.value = 'deep_only';
      return;
    }
    if (modeSelect.value === 'lite_only' || modeSelect.value === 'mid_only' || modeSelect.value === 'deep_full') {
      if (val === 'LITE') modeSelect.value = 'lite_only';
      else if (val === 'MID') modeSelect.value = 'mid_only';
      else if (val === 'FULL') modeSelect.value = 'deep_full';
    }
  },

  async launchResearch(dateOverride = null, forceOverride = null, tickerOverride = null, tierOverride = null) {
    let rawInput = (tickerOverride || '').trim();
    if (!rawInput) {
      const tickerInput = document.getElementById('ticker-input');
      rawInput = (tickerInput ? tickerInput.value : '').trim();
    }
    if (!rawInput && this._currentTicker) {
      rawInput = this._currentTicker.trim();
    }
    if (!rawInput && window.AppState && window.AppState.activeTicker) {
      rawInput = window.AppState.activeTicker.trim();
    }
    if (!rawInput) return alert('Please enter a ticker');

    // Support comma-separated or space-separated multiple tickers: e.g. "AAPL, MSFT, NVDA"
    const tickers = rawInput.split(/[,\s]+/).map(t => t.trim().toUpperCase()).filter(Boolean);
    if (tickers.length === 0) return alert('Please enter a valid ticker');

    const targetDate = dateOverride || null;
    const modeSelect = document.getElementById('mode-select');
    let mode = modeSelect ? modeSelect.value : 'full';

    const tierSelect = document.getElementById('tier-select');
    let tier = (tierOverride !== null && tierOverride !== undefined)
      ? tierOverride
      : (tierSelect ? tierSelect.value : 'MID');

    if (tier === 'CLOUD') {
      // Cloud is a provider switch, not a local triage pass: never run local LLM stages.
      mode = 'deep_only';
    } else if (mode === 'lite_only') {
      mode = 'deep_only';
      tier = 'LITE';
    } else if (mode === 'mid_only') {
      mode = 'deep_only';
      tier = 'MID';
    } else if (mode === 'deep_full') {
      mode = 'deep_only';
      tier = 'FULL';
    }

    const forceCheckbox = document.getElementById('research-force-checkbox');
    const force = (forceOverride !== null && forceOverride !== undefined) 
      ? forceOverride 
      : (forceCheckbox ? forceCheckbox.checked : false);

    try {
      let startedCount = 0;
      let queuedCount = 0;
      let alreadyActiveCount = 0;
      let lastRes = null;

      for (const t of tickers) {
        if (window.AppUtils && AppUtils.showToast && tickers.length === 1) {
          const tierLabel = tier === 'CLOUD' ? 'Cloud' : (tier === 'FULL' ? 'Full Deep' : (tier === 'LITE' ? 'Lite' : 'Mid'));
          AppUtils.showToast(`🚀 Launching ${tierLabel} [${mode}] research for $${t}...`, 'info');
        }

        const res = await window.AppApi.triggerResearch(t, mode, targetDate, force, tier);
        lastRes = res;
        if (res && res.status === 'started') startedCount++;
        else if (res && res.status === 'queued') queuedCount++;
        else if (res && res.status === 'running') alreadyActiveCount++;
      }

      if (window.AppStatus) {
        await window.AppStatus.updateStatus();
        await window.AppStatus.loadJobs();
      }

      if (tickers.length === 1) {
        const t = tickers[0];
        if (lastRes && lastRes.status === 'started') {
          if (window.AppUtils && AppUtils.showToast) {
            AppUtils.showToast(`🚀 Started research for $${t} in open slot! (Job: ${lastRes.job_id})`, 'success');
          }
        } else if (lastRes && lastRes.status === 'queued') {
          if (window.AppUtils && AppUtils.showToast) {
            const slotMsg = (lastRes.active_slots !== undefined && lastRes.max_slots !== undefined)
              ? ` (${lastRes.active_slots}/${lastRes.max_slots})`
              : '';
            const busyLabel = tier === 'CLOUD' ? 'Cloud slots busy' : 'Hardware slots busy';
            AppUtils.showToast(`⏳ ${busyLabel}${slotMsg}. $${t} queued for research!`, 'info');
          }
        } else if (lastRes && lastRes.status === 'running') {
          if (window.AppUtils && AppUtils.showToast) {
            AppUtils.showToast(`⚡ Research already active for $${t}!`, 'info');
          }
        } else if (lastRes && lastRes.status === 'skipped') {
          const skipMsg = lastRes.message || `${t} already researched for ${lastRes.target_date || targetDate || 'today'}`;
          const tierLabel = tier === 'CLOUD' ? 'Cloud' : (tier === 'FULL' ? 'Full Deep' : (tier === 'LITE' ? 'Lite' : 'Mid'));
          const shouldForce = confirm(
            `⚡ ${t} already has a research report for ${lastRes.target_date || targetDate || 'today'}.\n\n` +
            `Do you want to FORCE a fresh ${tierLabel} Research pass now with live market data?`
          );
          if (shouldForce) {
            if (window.AppUtils && AppUtils.showToast) {
              AppUtils.showToast(`🚀 Forcing fresh ${tierLabel} research for $${t}...`, 'info');
            }
            return await this.launchResearch(targetDate, true, t, tier);
          } else {
            if (window.AppUtils && AppUtils.showToast) {
              AppUtils.showToast(`ℹ️ ${skipMsg}. Opening dossier...`, 'info');
            }
            if (typeof this.openReportModal === 'function') {
              this.openReportModal(lastRes.target_date || targetDate || null, t);
            }
          }
        }
      } else {
        if (window.AppUtils && AppUtils.showToast) {
          AppUtils.showToast(`📋 Dispatched ${tickers.length} tickers: ${startedCount} started, ${queuedCount} queued!`, 'success');
        }
      }

      // Automatically uncollapse active procs panel if hidden and scroll into view so user sees progress
      const procsEl = document.getElementById('active-procs-wrapper');
      if (procsEl) {
        if (procsEl.style.display === 'none') {
          this.toggleActiveProcsPanel();
        }
        setTimeout(() => {
          procsEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }, 100);
      }
    } catch (e) {
      if (window.AppUtils && AppUtils.showToast) {
        AppUtils.showToast(`Research Error: ${e.message}`, 'error');
      } else {
        alert(`Research Alert: ${e.message}`);
      }
    }
  },

  toggleActiveProcsPanel() {
    const el = document.getElementById('active-procs-wrapper');
    const btn = document.getElementById('btn-toggle-procs-panel');
    if (!el) return;
    const isHidden = el.style.display === 'none';
    el.style.display = isHidden ? 'block' : 'none';
    if (btn) btn.innerText = isHidden ? 'Collapse ▲' : 'Expand ▼';
    try { localStorage.setItem('launcher_procs_collapsed', isHidden ? '0' : '1'); } catch(e){}
  },

  _allTargets: [],
  _targetsSearchQuery: '',
  _collapsedTargetDates: new Set(),
  async loadWatchTargets() {
    if (window.AppWatchlist) {
      await window.AppWatchlist.loadWatchlist();
    }
    await this.refreshResearchQueue();
    await this.loadTastytradeAlerts();
    await this.loadTvBoard();
    await this.loadCalibrationScoreboard();
    await this.loadSchwabScreener();
  },

  _currentScreenerCandidates: [],
  _screenerSide: (function() {
    try { return localStorage.getItem('screener_side') || 'long'; } catch (e) { return 'long'; }
  })(),

  updateScreenerTabButtons() {
    const isShort = this._screenerSide === 'short';
    const longBtn = document.getElementById('screener-side-long-btn');
    const shortBtn = document.getElementById('screener-side-short-btn');
    const scanBtn = document.getElementById('btn-run-schwab-scan');
    const researchAllBtn = document.getElementById('btn-scrape-all-survivors');

    if (longBtn && shortBtn) {
      if (!isShort) {
        longBtn.style.background = 'var(--green)';
        longBtn.style.color = '#fff';
        longBtn.style.borderColor = 'var(--green)';
        longBtn.style.fontWeight = '800';
        longBtn.style.boxShadow = '0 0 8px rgba(16,185,129,0.3)';

        shortBtn.style.background = '';
        shortBtn.style.color = '';
        shortBtn.style.borderColor = '';
        shortBtn.style.fontWeight = '700';
        shortBtn.style.boxShadow = '';
      } else {
        shortBtn.style.background = 'var(--red)';
        shortBtn.style.color = '#fff';
        shortBtn.style.borderColor = 'var(--red)';
        shortBtn.style.fontWeight = '800';
        shortBtn.style.boxShadow = '0 0 8px rgba(239,68,68,0.3)';

        longBtn.style.background = '';
        longBtn.style.color = '';
        longBtn.style.borderColor = '';
        longBtn.style.fontWeight = '700';
        longBtn.style.boxShadow = '';
      }
    }

    if (scanBtn && !scanBtn.disabled) {
      scanBtn.innerHTML = isShort ? '🔍 Scan Ceiling Exhaustion' : '🔍 Scan Long Bases';
      scanBtn.title = isShort ? 'Scan 983 Schwab constituents for overextended ceiling stalls' : 'Scan 983 Schwab constituents for 20 EMA / 50 SMA coiling bases';
    }

    if (researchAllBtn) {
      researchAllBtn.innerHTML = isShort ? '🚀 Research All Shorts' : '🚀 Research All Longs';
      researchAllBtn.title = isShort ? 'Launch full deep research pipeline for all ceiling exhaustion candidates' : 'Launch full deep research pipeline for all coiled long candidates';
    }
  },

  setScreenerSide(side) {
    this._screenerSide = (side || 'long').toLowerCase();
    try { localStorage.setItem('screener_side', this._screenerSide); } catch (e) {}
    this.updateScreenerTabButtons();
    this.loadSchwabScreener();
  },

  async loadSchwabScreener(explicitDate = null) {
    const container = document.getElementById('schwab-screener-container');
    if (!container) return;
    this.updateScreenerTabButtons();

    try {
      const activeDate = explicitDate || null;
      const isShort = this._screenerSide === 'short';
      const data = await window.AppApi.getSchwabScreenerCandidates(activeDate, this._screenerSide);
      const allCandidates = (data && data.candidates) ? data.candidates : [];
      // Strictly filter out any stub/queue items that have neither price nor support level
      const candidates = allCandidates.filter(c => c && (c.price !== undefined && c.price !== null || c.support_level !== undefined && c.support_level !== null));
      this._currentScreenerCandidates = candidates;

      const countPill = document.getElementById('schwab-screener-status-pill');
      if (countPill) {
        const label = isShort ? 'Ceiling Exhaustion Setups' : 'Coiled Base Setups';
        countPill.innerText = `${candidates.length} ${label} (${data.date || 'Today'})`;
        countPill.style.color = isShort ? 'var(--red-light)' : 'var(--cyan-glow)';
        countPill.style.borderColor = isShort ? 'var(--red)' : 'var(--border)';
      }

      if (data && data.market_tide) {
        const tidePill = document.getElementById('schwab-market-tide-pill');
        if (tidePill) {
          if (isShort) {
            if (data.market_tide.bullish) {
              tidePill.innerText = `SPY Bullish (⚠️ Counter-Trend Fades)`;
              tidePill.style.color = '#f59e0b';
              tidePill.style.borderColor = '#d97706';
            } else {
              tidePill.innerText = `SPY Defensive (✅ Short Tide Confirmed)`;
              tidePill.style.color = 'var(--red-light)';
              tidePill.style.borderColor = 'var(--red)';
            }
          } else {
            tidePill.innerText = `SPY ${data.market_tide.trend_str || 'Bullish'}`;
            tidePill.style.color = data.market_tide.bullish ? 'var(--green-light)' : 'var(--red-light)';
            tidePill.style.borderColor = data.market_tide.bullish ? 'var(--green)' : 'var(--red)';
          }
        }
      }

      this._currentScreenerCandidates = candidates;
      this._currentScreenerData = data;
      this.updateScreenerFilterCounts(candidates);
      this.renderSchwabScreenerTable();
    } catch (e) {
      console.error(`Failed loading Schwab screener candidates: ${e}`);
      container.innerHTML = `<div style="color:var(--red-light); font-size:12px; padding:8px;">Failed loading screener: ${e.message}</div>`;
    }
  },

  setScreenerFilter(filterKey) {
    this._currentScreenerFilter = (filterKey || 'ALL').toUpperCase();
    ['ALL', 'REVERSALS', 'SQUEEZE', 'NR7', 'RUNWAY'].forEach(k => {
      const btn = document.getElementById(`ssf-${k.toLowerCase()}`);
      if (btn) {
        btn.classList.toggle('active', this._currentScreenerFilter === k);
      }
    });
    this.renderSchwabScreenerTable();
  },

  isReversalCandidate(c, isShort) {
    if (!c) return false;
    if (c.is_extreme_reversal) return true;
    if (isShort) {
      if (c.rev_zone_short !== undefined && Number(c.rev_zone_short) >= 4.0) return true;
      if (c.weinstein_stage === 3 || c.weinstein_stage === 4) return true;
      const p = (c.pattern || '').toLowerCase();
      if (p.includes('reversal') || p.includes('star') || p.includes('engulfing') || p.includes('man') || p.includes('harami') || p.includes('crows') || p.includes('shooting')) return true;
      const s = (c.screener_setup || '').toLowerCase();
      if (s.includes('exhaustion') || s.includes('fade') || s.includes('reversal')) return true;
    } else {
      if (c.rev_zone_long !== undefined && Number(c.rev_zone_long) >= 2.0) return true;
      if (c.weinstein_stage === 5 || c.weinstein_stage === 1) return true;
      const lane = (c.lane || '').toUpperCase();
      if (lane === 'REVERSAL' || lane === 'OVERSOLD' || lane === 'UNMEASURED') return true;
      const p = (c.pattern || '').toLowerCase();
      if (p.includes('reversal') || p.includes('hammer') || p.includes('harami') || p.includes('engulfing') || p.includes('morning') || p.includes('piercing') || p.includes('doji') || p.includes('hikkake')) return true;
      const s = (c.screener_setup || '').toLowerCase();
      if (s.includes('reversal') || s.includes('oversold') || s.includes('recovery') || s.includes('v-bottom')) return true;
    }
    return false;
  },

  updateScreenerFilterCounts(candidates) {
    const list = candidates || [];
    const isShort = this._screenerSide === 'short';
    const setB = (id, count) => {
      const el = document.getElementById(id);
      if (el) el.innerText = count;
    };
    setB('ssf-count-all', list.length);

    // Adapt button labels and titles to the current screener side (Long Bases vs Ceiling Exhaustion)
    const revBtn = document.getElementById('ssf-reversals');
    if (revBtn) {
      revBtn.innerHTML = isShort
        ? `⚡ Ceiling Stalls &amp; Fades (<span id="ssf-count-reversals">0</span>)`
        : `⚡ V-Bottom Reversals &amp; Recovery (<span id="ssf-count-reversals">0</span>)`;
      revBtn.title = isShort
        ? "Exhaustion at highs: Connors Overbought Zone (Z1+), Weinstein Stage 3/4 Distribution/Decline, or Bearish Reversal Pattern"
        : "V-Bottom Reversals & Recovery: Connors Extreme Reversal (Z1+), Weinstein Stage 5 Recovery, or Bullish Reversal Pattern";
    }

    const runwayBtn = document.getElementById('ssf-runway');
    if (runwayBtn) {
      runwayBtn.innerHTML = isShort
        ? `📉 Downside Runway (8%+) (<span id="ssf-count-runway">0</span>)`
        : `🚀 Open Runway (12%+) (<span id="ssf-count-runway">0</span>)`;
      runwayBtn.title = isShort
        ? "Substantial profit runway (>=8% downside room to 50 SMA support)"
        : "Substantial upside headroom (>=12% to next resistance)";
    }

    setB('ssf-count-reversals', list.filter(c => this.isReversalCandidate(c, isShort)).length);
    setB('ssf-count-squeeze', list.filter(c => Boolean(c.squeeze_on)).length);
    setB('ssf-count-nr7', list.filter(c => Boolean(c.nr7)).length);
    setB('ssf-count-runway', list.filter(c => (isShort ? (c.downside_to_50sma !== undefined && Number(c.downside_to_50sma) >= 8.0) : (c.headroom_pct !== undefined && Number(c.headroom_pct) >= 12.0))).length);
  },

  renderSchwabScreenerTable() {
    const container = document.getElementById('schwab-screener-container');
    if (!container) return;
    const all = this._currentScreenerCandidates || [];
    const filterKey = (this._currentScreenerFilter || 'ALL').toUpperCase();
    const isShort = this._screenerSide === 'short';

    let candidates = all;
    if (filterKey === 'REVERSALS') {
      candidates = all.filter(c => this.isReversalCandidate(c, isShort));
    } else if (filterKey === 'SQUEEZE') {
      candidates = all.filter(c => Boolean(c.squeeze_on));
    } else if (filterKey === 'NR7') {
      candidates = all.filter(c => Boolean(c.nr7));
    } else if (filterKey === 'RUNWAY') {
      candidates = all.filter(c => (isShort ? (c.downside_to_50sma !== undefined && Number(c.downside_to_50sma) >= 8.0) : (c.headroom_pct !== undefined && Number(c.headroom_pct) >= 12.0)));
    }

    if (candidates.length === 0) {
      if (all.length > 0) {
        container.innerHTML = `
          <div style="color:var(--text-muted); font-size:12.5px; padding:24px 8px; text-align:center;">
            <span>No candidates match filter <strong>"${filterKey}"</strong> out of ${all.length} scanned setups.</span>
            <div style="margin-top:8px;">
              <button class="btn secondary" onclick="AppSwing.setScreenerFilter('ALL')" style="padding:3px 10px; font-size:11.5px; font-weight:700;">Show All ${all.length} Setups</button>
            </div>
          </div>
        `;
      } else {
        const dStr = (this._currentScreenerData && this._currentScreenerData.date) ? this._currentScreenerData.date : 'today';
        container.innerHTML = `
          <div style="color:var(--text-muted); font-size:12.5px; padding:16px 8px; text-align:center;">
            <span>No ${isShort ? 'ceiling exhaustion' : 'pre-move compression'} setups found for ${dStr}. Click <strong>"${isShort ? 'Scan Ceiling Exhaustion' : 'Scan Long Bases'}"</strong> above to scan the 983 Schwab constituents live!</span>
          </div>
        `;
      }
      return;
    }

    let html = '';
    if (!isShort) {
      // LONG BASING TABLE
      html = `
        <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px;">
          <thead>
            <tr style="border-bottom:1px solid var(--border); background:var(--bg-subtle);">
                <th style="text-align:left; padding:8px 10px;">Ticker</th>
                <th style="text-align:right; padding:8px 10px;">Price</th>
                <th style="text-align:right; padding:8px 10px;">Stop Floor</th>
                <th style="text-align:right; padding:8px 10px;">Ceiling</th>
                <th style="text-align:center; padding:8px 10px;">Long R:R</th>
                <th style="text-align:center; padding:8px 10px;">Stage</th>
                <th style="text-align:center; padding:8px 10px;">Rev Zone</th>
                <th style="text-align:center; padding:8px 10px;">PB Funnel</th>
                <th style="text-align:center; padding:8px 10px;"
                    title="Stop distance in ATR. Corpus median is 0.69 ATR and 65% of stops get hit; under 0.7 ATR the R:R is an artifact.">Stop ATR</th>
                <th style="text-align:center; padding:8px 10px;">Proxy R:R</th>
                <th style="text-align:center; padding:8px 10px;"
                    title="Measured win rate / expectancy for this lane and PB state. Replaces the retired priority-tier badge.">Lane Prior</th>
                <th style="text-align:left; padding:8px 10px;">Support Anchor</th>
                <th style="text-align:center; padding:8px 10px;">Posture / Headroom</th>
                <th style="text-align:center; padding:8px 10px;">Squeeze (SQZ)</th>
                <th style="text-align:center; padding:8px 10px;">NR7 Bar</th>
                <th style="text-align:right; padding:8px 10px;">RS vs SPY</th>
                <th style="text-align:center; padding:8px 10px;">Tastytrade Vol</th>
                <th style="text-align:center; padding:8px 10px;">Live Actions</th>
              </tr>
            </thead>
            <tbody>
        `;

        candidates.forEach(c => {
          const sym = c.Symbol || c.Ticker;
          const px = c.price ? `$${Number(c.price).toFixed(2)}` : '-';
          const sup = c.support_level ? `$${Number(c.support_level).toFixed(2)}` : '-';
          const stop = c.stop_level ? `$${Number(c.stop_level).toFixed(2)}` : sup;
          const ceil = c.ceiling_level ? `$${Number(c.ceiling_level).toFixed(2)}` : '-';
          const longRR = (c.long_rr !== undefined && c.long_rr !== null) ? `${Number(c.long_rr).toFixed(1)}:1` : 'n/a';
          const longRRBadge = longRR !== 'n/a' ? `<span class="badge" style="background:#ecfdf5; color:#065f46; border:1px solid #a7f3d0; font-weight:800; font-size:11.5px;">${longRR}</span>` : `<span style="color:var(--text-muted); font-size:11px;">n/a</span>`;
          const setup = c.screener_setup || '20 EMA';
          const sqzBadge = c.squeeze_on ? `<span class="badge" style="background:#ecfdf5; color:#059669; border:1px solid #a7f3d0; font-weight:700;">🔥 SQUEEZE</span>` : `<span style="color:var(--text-muted);">No</span>`;
          const nr7Badge = c.nr7 ? `<span class="badge" style="background:#eff6ff; color:#2563eb; border:1px solid #bfdbfe; font-weight:700;">NR7</span>` : `<span style="color:var(--text-muted);">-</span>`;
          const rsVal = c.relative_strength_20d !== undefined ? Number(c.relative_strength_20d).toFixed(1) : null;
          const rsBadge = rsVal ? `<span style="color:${Number(rsVal) >= 0 ? 'var(--green-light)' : 'var(--red-light)'}; font-weight:700;">${Number(rsVal) >= 0 ? '+' : ''}${rsVal}%</span>` : '-';
          const pos52Str = (c.pos_52w !== undefined && c.pos_52w > 0) ? ` [${Number(c.pos_52w).toFixed(0)}% Base]` : '';

          // Tastytrade Volatility & 24/7 Cloud Alert Badge
          let ttBadge = '<span style="color:var(--text-muted); font-size:11px;">-</span>';
          if (c.tastytrade && c.tastytrade.connected) {
            const ivr = (c.tastytrade.iv_rank !== null && c.tastytrade.iv_rank !== undefined) ? `${Number(c.tastytrade.iv_rank).toFixed(0)}%` : '-';
            const ivp = (c.tastytrade.iv_percentile !== null && c.tastytrade.iv_percentile !== undefined) ? `${Number(c.tastytrade.iv_percentile).toFixed(0)}%` : '-';
            const hv30 = (c.tastytrade.hv30 !== null && c.tastytrade.hv30 !== undefined) ? `${Number(c.tastytrade.hv30).toFixed(0)}%` : '-';
            const diff = (c.tastytrade.iv_hv_diff !== null && c.tastytrade.iv_hv_diff !== undefined) ? `${Number(c.tastytrade.iv_hv_diff) > 0 ? '+' : ''}${Number(c.tastytrade.iv_hv_diff).toFixed(0)}%` : null;
            const alertTag = c.tastytrade_alert_active ? `<span class="badge" style="background:rgba(239,68,68,0.18); color:#f87171; border:1px solid rgba(239,68,68,0.4); font-size:9.5px; padding:1px 4px; margin-top:2px;" title="24/7 Cloud Quote Alert Active on Tastytrade Mobile">🔔 Cloud Alert</span>` : '';

            ttBadge = `
              <div style="display:flex; flex-direction:column; gap:2px; align-items:center;">
                <span class="badge" style="background:rgba(239,68,68,0.12); color:#f87171; border:1px solid rgba(239,68,68,0.3); font-weight:700; font-size:11px;" title="Tastytrade IV Rank: ${ivr} | IV Percentile: ${ivp} | 30d HV: ${hv30}${diff ? ' | IV-HV: ' + diff : ''}">
                  IVR ${ivr}
                </span>
                ${diff ? `<span style="font-size:9.5px; color:var(--text-muted);" title="IV-HV Spread">IV-HV ${diff}</span>` : ''}
                ${alertTag}
              </div>
            `;
          }

          // Pine Screener Model Badges
          const stageNum = c.weinstein_stage !== undefined ? Number(c.weinstein_stage) : 1;
          let stageBadge = `<span class="badge" style="background:#eff6ff; color:#2563eb; font-weight:700;">Stg 1 (Base)</span>`;
          if (stageNum === 2) {
            stageBadge = `<span class="badge" style="background:#ecfdf5; color:#059669; font-weight:800; border:1px solid #a7f3d0;">Stg 2 (Adv)</span>`;
          } else if (stageNum === 3) {
            stageBadge = `<span class="badge" style="background:#fef3c7; color:#d97706; font-weight:700;">Stg 3 (Dist)</span>`;
          } else if (stageNum === 4) {
            stageBadge = `<span class="badge" style="background:#fee2e2; color:#dc2626; font-weight:800; border:1px solid #fca5a5;">Stg 4 (Dec)</span>`;
          } else if (stageNum === 5) {
            stageBadge = `<span class="badge" style="background:#f3e8ff; color:#9333ea; font-weight:700;">Stg 5 (Rec)</span>`;
          }

          const revLong = c.rev_zone_long !== undefined ? Number(c.rev_zone_long) : 0.0;
          let revBadge = `<span style="color:var(--text-muted); font-size:11px;">-</span>`;
          if (c.is_extreme_reversal || revLong >= 7.0) {
            revBadge = `<span class="badge" style="background:rgba(16,185,129,0.22); color:#34d399; border:1px solid #10b981; font-weight:800;" title="Connors Extreme Reversal Zone (86-91% Win Rate Setup)">⚡ Z1+ (${revLong.toFixed(1)})</span>`;
          } else if (revLong >= 4.0) {
            revBadge = `<span class="badge" style="background:rgba(59,130,246,0.15); color:#60a5fa; font-weight:700;">Z2 (${revLong.toFixed(1)})</span>`;
          }

          // The legacy composite score is gone from this column. Measured over 348,879 replayed bars,
          // MEDIUM_PRIORITY is -0.063R era-stable and HIGH_PRIORITY's +0.417R is 99% PB with a
          // -1R median, so the tier badge was displaying a proxy-R:R artifact as if it were
          // skill. What is shown instead is the lane's measured prior.
          const priorWin = c.display_prior_win !== undefined && c.display_prior_win !== null ? Number(c.display_prior_win) : null;
          const priorEv = c.display_prior_ev !== undefined && c.display_prior_ev !== null ? Number(c.display_prior_ev) : null;
          const priorBadge = priorWin === null
            ? `<span style="color:var(--text-muted); font-size:11px;"
                 title="No lane prior on file for this R:R tier and PB state.">–</span>`
            : `<span class="badge" style="font-size:10.5px; font-weight:800; font-family:var(--font-mono);
                        color:${priorEv > 0.05 ? '#10b981' : (priorEv < 0 ? '#f87171' : 'var(--text-muted)')};"
                 title="Measured win rate and expectancy for this lane${c.pb_bucket === 'PB' ? ' with the PB funnel set' : ''} (post-2020 onsets).">
                 ${priorWin.toFixed(0)}% / ${priorEv >= 0 ? '+' : ''}${priorEv.toFixed(2)}R</span>`;

          // PB funnel is the autonomous-dispatch gate (long side). proxy_rr is the tiebreak.
          let pbBadge = `<span style="color:var(--text-muted); font-size:11px;"
                             title="PB funnel not measured on this bar.">– unmeasured</span>`;
          if (c.pb_funnel === true || c.pb_funnel === 1) {
            pbBadge = `<span class="badge" style="background:rgba(16,185,129,0.2); color:#10b981; border:1px solid rgba(16,185,129,0.5); font-weight:800; font-size:11px;" title="PB funnel set — autonomous dispatch eligible (era-stable positive)">✅ PB</span>`;
          } else if (c.pb_funnel === false || c.pb_funnel === 0) {
            pbBadge = `<span class="badge" style="background:rgba(239,68,68,0.15); color:#f87171; border:1px solid rgba(239,68,68,0.4); font-weight:700; font-size:11px;" title="No PB funnel — post-2020 non-PB onsets measure +0.012R (noise). A measured exclusion.">⛔ no PB</span>`;
          }
          // Stop width in ATR. A stop inside daily noise makes the R:R column meaningless.
          const stopAtrVal = c.stop_width_atr !== undefined && c.stop_width_atr !== null ? Number(c.stop_width_atr) : null;
          const stopAtrCell = stopAtrVal === null
            ? `<span style="color:var(--text-muted); font-size:11px;" title="No ATR available for this candidate.">–</span>`
            : (() => {
                const tight = stopAtrVal < 0.7;
                return `<span style="font-family:var(--font-mono); font-weight:${tight ? 800 : 600}; font-size:11px;
                               color:${tight ? 'var(--amber)' : 'var(--text-main)'};"
                             title="${tight ? 'Stop is inside daily noise (<0.7 ATR). Corpus median is 0.69 ATR and 65% of stops are hit — the R:R on this row is an artifact.' : 'Stop distance in ATR'}">
                        ${stopAtrVal.toFixed(2)}${tight ? ' ⚠️' : ''}</span>`;
              })();
          const proxyRr = c.proxy_rr !== undefined && c.proxy_rr !== null
            ? `<span class="badge" style="font-size:11px; font-family:var(--font-mono); color:${Number(c.proxy_rr) >= 3 ? '#10b981' : 'var(--text-muted)'};">${Number(c.proxy_rr).toFixed(2)}</span>`
            : `<span style="color:var(--text-muted); font-size:11px;">–</span>`;

          let postureBadge = '-';
          if (c.headroom_pct !== undefined && Number(c.headroom_pct) >= 12.0) {
            postureBadge = `<span class="badge" style="background:#ecfdf5; color:#047857; border:1px solid #a7f3d0; font-weight:700;" title="Substantial upside room to resistance. Ground floor swing edge.">🚀 OPEN RUNWAY (+${Number(c.headroom_pct).toFixed(1)}%)${pos52Str}</span>`;
          } else if (c.headroom_pct !== undefined) {
            postureBadge = `<span class="badge" style="background:#eff6ff; color:#1d4ed8; border:1px solid #bfdbfe; font-weight:600;">MID PULLBACK (+${Number(c.headroom_pct).toFixed(1)}%)${pos52Str}</span>`;
          }

          const compName = window.AppUtils ? AppUtils.getCompanyName(sym) : sym;
          const compTitle = (compName || sym).replace(/"/g, '&quot;');

          // Render all qualified screener candidates at full visibility with active research buttons
          html += `
            <tr style="border-bottom:1px solid var(--border); transition:background 0.2s;"
                onmouseover="this.style.background='var(--bg-hover)'" onmouseout="this.style.background='transparent'">
              <td style="padding:8px 10px;">
                <button class="ticker-pill-btn" onclick="AppSwing.openReportModal(null, '${sym}')" style="font-weight:800; padding:2px 8px; font-size:12px; cursor:pointer;" title="${compTitle} ($${sym}) - Click to open /research/${sym}" data-ticker="${sym}">$${sym}</button>
              </td>
              <td style="text-align:right; padding:8px 10px; font-weight:700; font-family:var(--font-mono);">${px}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono); color:var(--red-light);">${stop}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono); color:var(--text-muted);">${ceil}</td>
              <td style="text-align:center; padding:8px 10px;">${longRRBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${stageBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${revBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${pbBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${stopAtrCell}</td>
              <td style="text-align:center; padding:8px 10px;">${proxyRr}</td>
              <td style="text-align:center; padding:8px 10px;">${priorBadge}</td>
              <td style="padding:8px 10px; color:var(--blue); font-weight:600;">
                ${setup} (${sup})
                ${c.pattern && c.pattern !== 'Support Coil' ? `<div style="font-size:11px; margin-top:2px; font-weight:700; color:#059669;" title="TA-Lib Bullish Candlestick Pattern">🕯️ ${c.pattern}</div>` : ''}
                ${(c.lane === 'REVERSAL' || c.is_extreme_reversal || (c.rev_zone_long && Number(c.rev_zone_long) >= 2.0)) ? `<div style="margin-top:3px;"><span class="badge" style="background:rgba(168,85,247,0.18); color:#c084fc; border:1px solid #a855f7; font-weight:800; font-size:10px;" title="Quiet Smart Money / Whale Absorption: Reversal candle with volume exhaustion at floor">🐳 Whale Absorption</span></div>` : ''}
              </td>
              <td style="text-align:center; padding:8px 10px;">${postureBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${sqzBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${nr7Badge}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono);">${rsBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${ttBadge}</td>
              <td style="text-align:center; padding:8px 10px;">
                <div style="display:inline-flex; gap:5px; align-items:center;">
                  <a href="/options-flow?ticker=${encodeURIComponent(sym)}" target="_blank" class="btn secondary" style="padding:2px 7px; font-size:11px; font-weight:700; color:var(--cyan); text-decoration:none; display:inline-flex; align-items:center; gap:2px;" title="Inspect Institutional Whale Options Flow & Dealer Gamma for $${sym}">
                    🌊 Flow ↗
                  </a>
                  <a href="https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=D" target="_blank" class="btn secondary" style="padding:2px 7px; font-size:11px; font-weight:700; color:var(--blue); text-decoration:none; display:inline-flex; align-items:center; gap:2px;" title="Open directly in TradingView with Rev - Enhanced v2 & R-VRVP Indicators">
                    📊 Rev v2 ↗
                  </a>
                  <button class="btn secondary" onclick="AppSwing.openTradingViewModal('${sym}', 'D')" style="padding:2px 7px; font-size:11px; font-weight:700;" title="Open Interactive TradingView Modal">
                    📈 Modal
                  </button>
                  <button class="btn secondary" onclick="AppSwing.setTicker('${sym}'); AppSwing.launchResearch();" style="padding:2px 7px; font-size:11px; font-weight:700;" title="Queue Full Deep Research">
                    ⚡ Deep Research
                  </button>
                </div>
              </td>
            </tr>
          `;
        });
      } else {
        // PRIME SHORT TABLE
        html = `
          <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px;">
            <thead>
              <tr style="border-bottom:1px solid var(--border); background:var(--bg-subtle);">
                <th style="text-align:left; padding:8px 10px;">Ticker</th>
                <th style="text-align:right; padding:8px 10px;">Price</th>
                <th style="text-align:right; padding:8px 10px;">Stop Loss</th>
                <th style="text-align:right; padding:8px 10px;">Ceiling Resist</th>
                <th style="text-align:right; padding:8px 10px;">Dist to Ceil</th>
                <th style="text-align:center; padding:8px 10px;">Short R:R</th>
                <th style="text-align:center; padding:8px 10px;">Stage</th>
                <th style="text-align:center; padding:8px 10px;">Rev Short</th>
                <th style="text-align:center; padding:8px 10px;">Legacy Score</th>
                <th style="text-align:right; padding:8px 10px;">50 SMA Target</th>
                <th style="text-align:right; padding:8px 10px;">Profit Runway</th>
                <th style="text-align:center; padding:8px 10px;">Squeeze (SQZ)</th>
                <th style="text-align:center; padding:8px 10px;">NR7 Bar</th>
                <th style="text-align:right; padding:8px 10px;">Ext vs 200 SMA</th>
                <th style="text-align:center; padding:8px 10px;">Exhaustion Pattern</th>
                <th style="text-align:center; padding:8px 10px;">Tastytrade Vol</th>
                <th style="text-align:center; padding:8px 10px;">Live Actions</th>
              </tr>
            </thead>
            <tbody>
        `;

        candidates.forEach(c => {
          const sym = c.Symbol || c.Ticker;
          const px = c.price ? `$${Number(c.price).toFixed(2)}` : '-';
          const stop = c.stop_level ? `$${Number(c.stop_level).toFixed(2)}` : '-';
          const ceil = c.ceiling_level ? `$${Number(c.ceiling_level).toFixed(2)}` : '-';
          const ceilDist = c.headroom_pct !== undefined ? `+${Number(c.headroom_pct).toFixed(1)}%` : '-';
          const ext200 = c.ext_200_pct !== undefined ? `+${Number(c.ext_200_pct).toFixed(1)}%` : '-';
          const tgt = c.target_level ? `$${Number(c.target_level).toFixed(2)}` : '-';
          const downPct = (c.downside_to_50sma !== undefined && c.downside_to_50sma !== null) ? Number(c.downside_to_50sma).toFixed(1) : null;
          const rr = (c.short_rr !== undefined && c.short_rr !== null) ? `${Number(c.short_rr).toFixed(1)}:1` : 'n/a';
          const rrBadge = rr !== 'n/a' ? `<span class="badge" style="background:rgba(239,68,68,0.15); color:#f87171; border:1px solid rgba(239,68,68,0.4); font-weight:800; font-size:11.5px;">${rr}</span>` : `<span style="color:var(--text-muted); font-size:11px;">n/a</span>`;
          const runwayBadge = downPct !== null ? `<span class="badge" style="background:rgba(16,185,129,0.15); color:#34d399; border:1px solid rgba(16,185,129,0.4); font-weight:700;">+${downPct}%</span>` : `<span style="color:var(--text-muted);">-</span>`;
          const sqzBadge = c.squeeze_on ? `<span class="badge" style="background:rgba(239,68,68,0.15); color:#f87171; border:1px solid rgba(239,68,68,0.4); font-weight:700;">🔥 SQUEEZE</span>` : `<span style="color:var(--text-muted);">No</span>`;
          const nr7Badge = c.nr7 ? `<span class="badge" style="background:#eff6ff; color:#2563eb; border:1px solid #bfdbfe; font-weight:700;">NR7</span>` : `<span style="color:var(--text-muted);">-</span>`;

          // Tastytrade Volatility & 24/7 Cloud Alert Badge
          let ttBadge = '<span style="color:var(--text-muted); font-size:11px;">-</span>';
          if (c.tastytrade && c.tastytrade.connected) {
            const ivr = (c.tastytrade.iv_rank !== null && c.tastytrade.iv_rank !== undefined) ? `${Number(c.tastytrade.iv_rank).toFixed(0)}%` : '-';
            const ivp = (c.tastytrade.iv_percentile !== null && c.tastytrade.iv_percentile !== undefined) ? `${Number(c.tastytrade.iv_percentile).toFixed(0)}%` : '-';
            const hv30 = (c.tastytrade.hv30 !== null && c.tastytrade.hv30 !== undefined) ? `${Number(c.tastytrade.hv30).toFixed(0)}%` : '-';
            const diff = (c.tastytrade.iv_hv_diff !== null && c.tastytrade.iv_hv_diff !== undefined) ? `${Number(c.tastytrade.iv_hv_diff) > 0 ? '+' : ''}${Number(c.tastytrade.iv_hv_diff).toFixed(0)}%` : null;
            const alertTag = c.tastytrade_alert_active ? `<span class="badge" style="background:rgba(239,68,68,0.18); color:#f87171; border:1px solid rgba(239,68,68,0.4); font-size:9.5px; padding:1px 4px; margin-top:2px;" title="24/7 Cloud Quote Alert Active on Tastytrade Mobile">🔔 TT Alert</span>` : '';

            ttBadge = `
              <div style="display:flex; flex-direction:column; gap:2px; align-items:center;">
                <span class="badge" style="background:rgba(239,68,68,0.12); color:#f87171; border:1px solid rgba(239,68,68,0.3); font-weight:700; font-size:11px;" title="Tastytrade IV Rank: ${ivr} | IV Percentile: ${ivp} | 30d HV: ${hv30}${diff ? ' | IV-HV: ' + diff : ''}">
                  IVR ${ivr}
                </span>
                ${diff ? `<span style="font-size:9.5px; color:var(--text-muted);" title="IV-HV Spread">IV-HV ${diff}</span>` : ''}
                ${alertTag}
              </div>
            `;
          }

          // Pine Screener Model Badges
          const stageNum = c.weinstein_stage !== undefined ? Number(c.weinstein_stage) : 3;
          let stageBadge = `<span class="badge" style="background:#fef3c7; color:#d97706; font-weight:700;">Stg 3 (Dist)</span>`;
          if (stageNum === 4) {
            stageBadge = `<span class="badge" style="background:#fee2e2; color:#dc2626; font-weight:800; border:1px solid #fca5a5;">Stg 4 (Dec)</span>`;
          } else if (stageNum === 2) {
            stageBadge = `<span class="badge" style="background:#ecfdf5; color:#059669; font-weight:700;">Stg 2 (Adv)</span>`;
          }

          const revShort = c.rev_zone_short !== undefined ? Number(c.rev_zone_short) : 0.0;
          let revBadge = `<span style="color:var(--text-muted); font-size:11px;">-</span>`;
          if (c.is_extreme_reversal || revShort >= 7.0) {
            revBadge = `<span class="badge" style="background:rgba(239,68,68,0.22); color:#f87171; border:1px solid #ef4444; font-weight:800;" title="Connors Extreme Overbought Rejection Zone">⚡ Z1+ (${revShort.toFixed(1)})</span>`;
          } else if (revShort >= 4.0) {
            revBadge = `<span class="badge" style="background:rgba(249,115,22,0.15); color:#fb923c; font-weight:700;">Z2 (${revShort.toFixed(1)})</span>`;
          }

          const prioScore = (c.priority_score !== undefined && c.priority_score !== null) ? Number(c.priority_score) : null;
          // Shorts: the PB gate is LONG-side only and the short scan is unchanged here, so the
          // legacy score still labels this table. Display only.
          const prioBadge = prioScore !== null ? `<span class="badge" title="Legacy composite score — display only, no longer a dispatch gate" style="color:var(--text-muted); border:1px solid var(--border); font-size:11px;">${prioScore.toFixed(0)}</span>` : `<span style="color:var(--text-muted); font-size:11px;">n/a</span>`;

          const pat = c.pattern || 'Ceiling Stall';
          let patBadge = `<span class="badge" style="background:rgba(245,158,11,0.15); color:#fbbf24; border:1px solid rgba(245,158,11,0.3); font-weight:700;">🧱 ${pat}</span>`;
          if (pat.includes('Shooting Star') || pat.includes('Evening Star')) {
            patBadge = `<span class="badge" style="background:rgba(239,68,68,0.18); color:#f87171; border:1px solid rgba(239,68,68,0.4); font-weight:800;" title="TA-Lib Confirmed Candlestick Rejection">⭐ ${pat}</span>`;
          } else if (pat.includes('Engulfing') || pat.includes('Dark Cloud')) {
            patBadge = `<span class="badge" style="background:rgba(220,38,38,0.18); color:#ef4444; border:1px solid rgba(220,38,38,0.4); font-weight:800;" title="TA-Lib Bearish Momentum Engulfing">🔻 ${pat}</span>`;
          } else if (pat.includes('Hanging Man') || pat.includes('Harami') || pat.includes('Hikkake') || pat.includes('Crows')) {
            patBadge = `<span class="badge" style="background:rgba(249,115,22,0.18); color:#fb923c; border:1px solid rgba(249,115,22,0.4); font-weight:800;" title="TA-Lib Reversal Pattern">⚡ ${pat}</span>`;
          } else if (pat.includes('Doji') || pat.includes('Spinning Top')) {
            patBadge = `<span class="badge" style="background:rgba(168,85,247,0.15); color:#c084fc; border:1px solid rgba(168,85,247,0.3); font-weight:700;" title="TA-Lib Indecision / Exhaustion at Highs">⚖️ ${pat}</span>`;
          } else if (pat.includes('NR7')) {
            patBadge = `<span class="badge" style="background:rgba(59,130,246,0.15); color:#60a5fa; border:1px solid rgba(59,130,246,0.3); font-weight:700;" title="NR7 Volatility Contraction">📦 ${pat}</span>`;
          }

          const compName = window.AppUtils ? AppUtils.getCompanyName(sym) : sym;
          const compTitle = (compName || sym).replace(/"/g, '&quot;');

          html += `
            <tr style="border-bottom:1px solid var(--border); transition:background 0.2s;" onmouseover="this.style.background='var(--bg-hover)'" onmouseout="this.style.background='transparent'">
              <td style="padding:8px 10px;">
                <button class="ticker-pill-btn" onclick="AppSwing.openReportModal(null, '${sym}')" style="font-weight:800; padding:2px 8px; font-size:12px; cursor:pointer; color:var(--red-light); border-color:#fca5a5;" title="${compTitle} ($${sym}) - Click to open /research/${sym}" data-ticker="${sym}">$${sym}</button>
              </td>
              <td style="text-align:right; padding:8px 10px; font-weight:700; font-family:var(--font-mono);">${px}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono); font-weight:700; color:var(--rose-light);">${stop}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono); font-weight:600; color:#fbbf24;">${ceil}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono); color:var(--text-muted);">${ceilDist}</td>
              <td style="text-align:center; padding:8px 10px;">${rrBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${stageBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${revBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${prioBadge}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono); font-weight:700; color:var(--cyan-glow);">${tgt}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono);">${runwayBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${sqzBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${nr7Badge}</td>
              <td style="text-align:right; padding:8px 10px; font-family:var(--font-mono); font-weight:700; color:#fb923c;">${ext200}</td>
              <td style="text-align:center; padding:8px 10px;">${patBadge}</td>
              <td style="text-align:center; padding:8px 10px;">${ttBadge}</td>
              <td style="text-align:center; padding:8px 10px;">
                <div style="display:inline-flex; gap:5px; align-items:center;">
                  <a href="https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=D" target="_blank" class="btn secondary" style="padding:2px 7px; font-size:11px; font-weight:700; color:var(--blue); text-decoration:none; display:inline-flex; align-items:center; gap:2px;" title="Open directly in TradingView with Rev - Enhanced v2 & R-VRVP Indicators">
                    📊 Rev v2 ↗
                  </a>
                  <button class="btn secondary" onclick="AppSwing.openTradingViewModal('${sym}', 'D')" style="padding:2px 7px; font-size:11px; font-weight:700;" title="Open Interactive TradingView Modal">
                    📈 Modal
                  </button>
                  <button class="btn secondary" onclick="AppSwing.setTicker('${sym}'); AppSwing.launchResearch();" style="padding:2px 7px; font-size:11px; font-weight:700;" title="Queue Full Deep Research">
                    ⚡ Deep Research
                  </button>
                </div>
              </td>
            </tr>
          `;
        });
      }

      html += `</tbody></table>`;
      container.innerHTML = html;
  },

  async runSchwabScreenerScan() {
    const isShort = this._screenerSide === 'short';
    const btn = document.getElementById('btn-run-schwab-scan');
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = isShort ? '⏳ Scanning Shorts...' : '⏳ Scanning 983 Stocks...';
    }

    try {
      await window.AppApi.runSchwabScreenerScan(10, false, this._screenerSide || 'long');
      
      const startTime = Date.now();
      if (this._schwabScanTimer) clearInterval(this._schwabScanTimer);
      
      this._schwabScanTimer = setInterval(async () => {
        const elapsedSec = Math.floor((Date.now() - startTime) / 1000);
        if (btn) {
          btn.innerHTML = `⏳ Scanning ${isShort ? 'Shorts' : '983 Stocks'} (${elapsedSec}s)...`;
        }
        
        try {
          const status = await window.AppApi.getSchwabScanStatus();
          if (!status.running || elapsedSec >= 120) {
            clearInterval(this._schwabScanTimer);
            this._schwabScanTimer = null;
            if (btn) {
              btn.disabled = false;
              this.updateScreenerTabButtons();
            }
            await this.loadSchwabScreener();
            await this.refreshResearchQueue();
          }
        } catch (pollErr) {
          if (elapsedSec >= 75) {
            clearInterval(this._schwabScanTimer);
            this._schwabScanTimer = null;
            if (btn) {
              btn.disabled = false;
              this.updateScreenerTabButtons();
            }
            await this.loadSchwabScreener();
          }
        }
      }, 2000);
    } catch (e) {
      alert(`Screener Scan Error: ${e.message}`);
      if (btn) {
        btn.disabled = false;
        this.updateScreenerTabButtons();
      }
    }
  },

  async runAutonomousScreenerScan() {
    const isShort = this._screenerSide === 'short';
    const btn = document.getElementById('btn-run-autonomous-scan');
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = '🤖 Autonomous Pipeline...';
    }

    try {
      await window.AppApi.runAutonomousScreenerScan(10, this._screenerSide || 'long', 3);

      const startTime = Date.now();
      if (this._schwabScanTimer) clearInterval(this._schwabScanTimer);

      this._schwabScanTimer = setInterval(async () => {
        const elapsedSec = Math.floor((Date.now() - startTime) / 1000);
        if (btn) {
          btn.innerHTML = `🤖 Autonomous Pipeline (${elapsedSec}s)...`;
        }

        try {
          const status = await window.AppApi.getSchwabScanStatus();
          if (!status.running || elapsedSec >= 180) {
            clearInterval(this._schwabScanTimer);
            this._schwabScanTimer = null;
            if (btn) {
              btn.disabled = false;
              btn.innerHTML = '🤖 Autonomous Scan & Research';
            }
            await this.loadSchwabScreener();
            await this.refreshResearchQueue();
          }
        } catch (pollErr) {
          if (elapsedSec >= 120) {
            clearInterval(this._schwabScanTimer);
            this._schwabScanTimer = null;
            if (btn) {
              btn.disabled = false;
              btn.innerHTML = '🤖 Autonomous Scan & Research';
            }
            await this.loadSchwabScreener();
          }
        }
      }, 2000);
    } catch (e) {
      alert(`Autonomous Pipeline Error: ${e.message}`);
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = '🤖 Autonomous Scan & Research';
      }
    }
  },

  _lastContinuousScanTime: null,
  _continuousPollingTimer: null,

  async toggleContinuousScreenerPause() {
    try {
      const btn = document.getElementById('btn-toggle-screener-pause');
      if (btn) btn.disabled = true;
      const res = await fetch('/api/screener/toggle-pause', { method: 'POST' });
      const data = await res.json();
      const isPaused = Boolean(data.paused);
      if (window.AppUtils && AppUtils.showToast) {
        AppUtils.showToast(isPaused ? '⏸️ Schwab screener paused' : '▶️ Schwab screener resumed', isPaused ? 'warning' : 'success');
      }
      await this.pollContinuousScreenerStatus();
      if (btn) btn.disabled = false;
    } catch (e) {
      console.error('Failed to toggle screener pause:', e);
      const btn = document.getElementById('btn-toggle-screener-pause');
      if (btn) btn.disabled = false;
    }
  },

  async triggerContinuousScanNow() {
    try {
      if (window.AppUtils && AppUtils.showToast) {
        AppUtils.showToast('⚡ Triggering continuous Schwab 1000 & Tastytrade scan...', 'info');
      }
      const labelEl = document.getElementById('screener-continuous-status-text');
      if (labelEl) labelEl.innerText = '⚡ Triggering...';
      const res = await fetch('/api/screener/continuous-scan-now', { method: 'POST' });
      const data = await res.json();
      setTimeout(() => this.pollContinuousScreenerStatus(), 1000);
    } catch (e) {
      console.error('Trigger continuous scan failed:', e);
    }
  },

  async pollContinuousScreenerStatus() {
    try {
      const res = await fetch('/api/screener/continuous-status');
      if (!res.ok) return;
      const s = await res.json();

      const labelEl = document.getElementById('screener-continuous-status-text');
      const timerEl = document.getElementById('screener-next-scan-timer');
      const badgeEl = document.getElementById('screener-continuous-badge');
      const ttBadgeEl = document.getElementById('screener-tastytrade-badge');
      const btnPause = document.getElementById('btn-toggle-screener-pause');

      if (btnPause) {
        if (s.paused) {
          btnPause.innerHTML = '▶️ Resume Screener';
          btnPause.style.borderColor = '#10b981';
          btnPause.style.color = '#10b981';
          btnPause.title = 'Screener is currently paused. Click to resume automated scanning.';
        } else {
          btnPause.innerHTML = '⏸️ Pause Screener';
          btnPause.style.borderColor = '';
          btnPause.style.color = '';
          btnPause.title = 'Pause continuous automated scanning';
        }
      }

      if (ttBadgeEl) {
        if (s.tastytrade_connected) {
          ttBadgeEl.innerHTML = `<span>🍒 TT Vol &amp; Alerts</span><span style="font-size:9.5px; background:rgba(0,0,0,0.35); padding:1px 5px; border-radius:4px; margin-left:2px; color:var(--text-muted);">${s.active_alerts_registered || 0} Alerts</span>`;
          ttBadgeEl.style.color = '#f87171';
          ttBadgeEl.style.borderColor = 'rgba(239,68,68,0.4)';
        } else {
          ttBadgeEl.innerHTML = `<span>🍒 TT Connected</span>`;
          ttBadgeEl.style.color = '#f87171';
          ttBadgeEl.style.borderColor = 'rgba(239,68,68,0.3)';
        }
      }

      if (s.paused) {
        if (labelEl) labelEl.innerText = '⏸️ Screener Paused';
        if (timerEl) timerEl.innerText = 'Paused';
        if (badgeEl) {
          badgeEl.style.borderColor = 'rgba(245,158,11,0.4)';
          badgeEl.style.color = '#f59e0b';
          const dot = badgeEl.querySelector('.dot');
          if (dot) {
            dot.style.background = '#f59e0b';
            dot.style.boxShadow = '0 0 6px #f59e0b';
          }
        }
      } else if (s.is_scanning) {
        if (labelEl) labelEl.innerText = '⚡ Scanning 983 Stocks...';
        if (timerEl) timerEl.innerText = 'Live';
        if (badgeEl) {
          badgeEl.style.borderColor = '#3b82f6';
          badgeEl.style.color = 'var(--cyan)';
          const dot = badgeEl.querySelector('.dot');
          if (dot) {
            dot.style.background = '#3b82f6';
            dot.style.boxShadow = '0 0 6px #3b82f6';
          }
        }
      } else {
        if (labelEl) labelEl.innerText = '🤖 Continuous Active';
        if (timerEl) {
          const sec = s.seconds_until_next_scan || 0;
          const m = Math.floor(sec / 60);
          const remS = sec % 60;
          timerEl.innerText = m > 0 ? `(~${m}m)` : `(${remS}s)`;
        }
        if (badgeEl) {
          badgeEl.style.borderColor = 'rgba(16,185,129,0.35)';
          badgeEl.style.color = '#10b981';
          const dot = badgeEl.querySelector('.dot');
          if (dot) {
            dot.style.background = '#10b981';
            dot.style.boxShadow = '0 0 6px #10b981';
          }
        }
      }

      // Auto-refresh candidate table when a new scan finishes
      if (s.last_scan_time && s.last_scan_time !== this._lastContinuousScanTime) {
        const isInitial = this._lastContinuousScanTime === null;
        this._lastContinuousScanTime = s.last_scan_time;
        if (!isInitial) {
          if (window.AppUtils && AppUtils.showToast) {
            AppUtils.showToast(`✅ Continuous screener updated (${s.long_count} Longs, ${s.short_count} Shorts)`, 'success');
          }
          this.loadSchwabScreener();
        }
      }
    } catch (e) {
      console.debug('Continuous status poll error:', e);
    }
  },

  startContinuousScreenerPolling() {
    if (!document.getElementById('schwab-screener-container') && !document.getElementById('screener-continuous-status-text')) return;
    if (this._continuousPollingTimer) clearInterval(this._continuousPollingTimer);
    this.pollContinuousScreenerStatus();
    this._continuousPollingTimer = setInterval(() => this.pollContinuousScreenerStatus(), 8000);
  },

  async autoResearchAllSurvivors() {
    const isShort = this._screenerSide === 'short';
    if (!this._currentScreenerCandidates || this._currentScreenerCandidates.length === 0) {
      return alert(`No ${isShort ? 'ceiling exhaustion' : 'long basing'} survivors available. Run the Schwab scan first!`);
    }

    const label = isShort ? 'ceiling exhaustion' : 'coiled long';
    const total = this._currentScreenerCandidates.length;
    const conf = confirm(`Queue deep research for all ${total} ${label} candidates?\n(The system will automatically process 2 at a time based on hardware slots until all ${total} finish)`);
    if (!conf) return;

    let startedCount = 0;
    let queuedCount = 0;
    for (const c of this._currentScreenerCandidates) {
      const sym = c.Symbol || c.Ticker;
      if (sym) {
        try {
          const res = await window.AppApi.triggerResearch(sym, 'full');
          if (res && res.status === 'started') startedCount++;
          else if (res && res.status === 'queued') queuedCount++;
        } catch (e) {
          console.warn(`Could not queue ${sym}:`, e);
        }
      }
    }
    if (window.AppStatus) {
      await window.AppStatus.updateStatus();
      await window.AppStatus.loadJobs();
    }
    alert(`Queued all ${total} ${label} candidates!\n${startedCount} running immediately in open slots, ${queuedCount} queued to auto-process as slots free up.\nMonitor progress in Hardware/Processes.`);
  },

  toggleResearchQueue() {
    const container = document.getElementById('research-queue-container');
    if (container) {
      container.style.display = container.style.display === 'none' ? 'flex' : 'none';
    }
  },

  async refreshResearchQueue() {
    const container = document.getElementById('research-queue-container');
    if (container && container.style.display === 'none') return;
    const pillsEl = document.getElementById('research-queue-pills');
    if (!pillsEl) return;

    try {
      const activeDate = (window.AppState ? window.AppState.currentArchiveDate : null) || (document.getElementById('archive-date-select') ? document.getElementById('archive-date-select').value : null);
      const data = await window.AppApi.getResearchQueue(activeDate);
      const queue = (data && data.queue) ? data.queue : [];
      if (queue.length === 0) {
        pillsEl.innerHTML = '<span style="font-size:11px; color:var(--green-light); font-weight:700;">✅ All priority candidates researched!</span>';
        return;
      }

      pillsEl.innerHTML = queue.map(item => {
        const isReady = (item.status === 'READY_FOR_RESEARCH');
        const badgeColor = isReady ? 'var(--blue)' : 'var(--amber)';
        const btnStyle = isReady
          ? 'background:#eff6ff; border-color:#bfdbfe; color:#1d4ed8;'
          : 'background:#fffbeb; border-color:#fde68a; color:#b45309;';

        const compQ = window.AppUtils ? AppUtils.getCompanyName(item.ticker) : item.ticker;
        const compTitle = (compQ || item.ticker).replace(/"/g, '&quot;');

        return `
          <div style="display:inline-flex; align-items:center; gap:6px; background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:3px 8px; box-shadow:0 1px 2px rgba(0,0,0,0.03);">
            <strong style="color:var(--text-main); font-size:12px; cursor:help;" title="${compTitle}" data-ticker="${item.ticker}">$${item.ticker}</strong>
            <span style="font-size:10.5px; color:${badgeColor}; font-weight:600;">${item.reason}</span>
            <button class="btn secondary" onclick="AppSwing.runResearchAction('${item.ticker}', '${item.action}', '${item.date || ''}')" style="padding:2px 7px; font-size:10.5px; font-weight:700; ${btnStyle}">
              ${item.action_label}
            </button>
          </div>
        `;
      }).join('');
    } catch (e) {
      console.warn('Failed loading research queue:', e);
      pillsEl.innerHTML = '<span style="font-size:11px; color:var(--text-muted);">Queue scan unavailable.</span>';
    }
  },

  async runResearchAction(ticker, mode, date, tier = null) {
    this.setTicker(ticker);
    const modeSelect = document.getElementById('mode-select');
    if (modeSelect) modeSelect.value = mode || 'full';
    const tierSelect = document.getElementById('tier-select');
    if (tierSelect && tier) tierSelect.value = tier;
    await this.launchResearch(date, null, null, tier);
    setTimeout(() => this.refreshResearchQueue(), 3000);
  },

  renderWatchTargets() {
    const listEl = document.getElementById('targets-list');
    const countEl = document.getElementById('targets-count');
    if (!listEl) return;

    let targets = this._allTargets || [];
    const query = this._targetsSearchQuery;

    // Apply live search filter
    if (query) {
      targets = targets.filter(t => {
        const sym = (t.ticker || '').toLowerCase();
        const dt = (t.date || '').toLowerCase();
        const st = (t.status || '').toLowerCase();
        const opt = (t.options_summary || '').toLowerCase();
        const lp = String(t.last_price || '');
        return sym.includes(query) || dt.includes(query) || st.includes(query) || opt.includes(query) || lp.includes(query);
      });
    }

    if (countEl) {
      countEl.innerText = query ? `${targets.length} / ${this._allTargets.length} Targets` : `${targets.length} Targets`;
    }

    if (targets.length === 0) {
      listEl.innerHTML = query
        ? `<div style="color:var(--text-muted); font-size:13px; padding:20px; text-align:center;">No stalking targets match "<strong>${query}</strong>".</div>`
        : '<div style="color:var(--text-muted); font-size:13px; padding:20px; text-align:center;">No active watch targets registered in SQLite DB.</div>';
      return;
    }

    // Group targets by Date
    const grouped = {};
    targets.forEach(t => {
      const dt = t.date || 'Undated';
      if (!grouped[dt]) grouped[dt] = [];
      grouped[dt].push(t);
    });

    const sortedDates = Object.keys(grouped).sort((a, b) => b.localeCompare(a));
    const latestDate = sortedDates[0];

    listEl.innerHTML = sortedDates.map(dateStr => {
      const groupTargets = grouped[dateStr];
      const isAutoCollapsed = (!query && dateStr !== latestDate && !this._collapsedTargetDates.has(`EXP_${dateStr}`)) || this._collapsedTargetDates.has(dateStr);
      const isCollapsed = query ? false : isAutoCollapsed;

      const inZoneCount = groupTargets.filter(t => t.status === 'IN_ZONE').length;
      const stalkingCount = groupTargets.filter(t => t.status !== 'IN_ZONE').length;

      const cardsHtml = groupTargets.map(t => {
        const statusClass = t.status === 'IN_ZONE' ? 'in_zone' : 'stalking';
        const distSign = (t.distance_to_entry_pct >= 0 ? '+' : '');
        const distDisplay = t.distance_to_entry_pct !== null && t.distance_to_entry_pct !== undefined
          ? `${distSign}${Number(t.distance_to_entry_pct).toFixed(2)}%`
          : 'N/A';
        const optionsText = t.options_summary || 'No options structure defined';

        const spot = Number(t.last_price || 0);
        const stop = Number(t.tactical_stop || (spot * 0.95));
        const entry = Number(t.entry_zone_high || spot);
        const t1 = Number(t.target_1 || (spot * 1.05));
        const t2 = Number(t.target_2 || (spot * 1.10));
        const isShortTarget = (t.side === 'SHORT') || (stop > entry);
        const sideBadge = isShortTarget
          ? `<span class="badge" style="background:rgba(239,68,68,0.15); color:#f87171; border:1px solid rgba(239,68,68,0.4); font-weight:800; font-size:10px; margin-left:4px;">🔴 SHORT</span>`
          : `<span class="badge" style="background:rgba(16,185,129,0.15); color:#34d399; border:1px solid rgba(16,185,129,0.4); font-weight:800; font-size:10px; margin-left:4px;">🟢 LONG</span>`;

        const ladderLabels = isShortTarget ? `
          <span style="color:var(--rose-light);">Stop $${stop.toFixed(2)}</span>
          <span style="color:var(--amber-light);">Ceiling Entry $${entry.toFixed(2)}</span>
          <span style="color:var(--cyan-glow); font-weight:700;">Spot $${spot.toFixed(2)}</span>
          <span style="color:var(--emerald-light);">T1 $${t1.toFixed(2)}</span>
          <span style="color:var(--violet-light);">T2 $${t2.toFixed(2)}</span>
        ` : `
          <span style="color:var(--rose-light);">Stop $${stop.toFixed(2)}</span>
          <span style="color:var(--amber-light);">Entry $${entry.toFixed(2)}</span>
          <span style="color:var(--cyan-glow); font-weight:700;">Spot $${spot.toFixed(2)}</span>
          <span style="color:var(--emerald-light);">T1 $${t1.toFixed(2)}</span>
          <span style="color:var(--violet-light);">T2 $${t2.toFixed(2)}</span>
        `;

        const compT = window.AppUtils ? AppUtils.getCompanyName(t.ticker) : t.ticker;
        const compTitle = (compT || t.ticker).replace(/"/g, '&quot;');

        return `
          <div class="target-card">
            <div class="target-header">
              <div class="target-sym">
                <span class="target-sym-text" title="${compTitle} ($${t.ticker}) · Click to open /research/${t.ticker}" data-ticker="${t.ticker}" style="cursor:pointer;" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')">${t.ticker}</span>
                ${sideBadge}
                <span class="spot-badge">$${spot.toFixed(2)}</span>
                <span class="badge ${statusClass}">${t.status} (${distDisplay})</span>
              </div>
              <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')" style="padding:5px 12px; font-size:12px;">📑 Read Dossier</button>
            </div>
            
            <!-- Visual Price Ladder -->
            <div class="price-ladder-box">
              <div class="price-ladder-labels">
                ${ladderLabels}
              </div>
              <div class="price-ladder-track">
                <div class="price-ladder-progress" style="width: 100%;"></div>
              </div>
            </div>

            <div class="levels-row">
              <div class="level-col"><label>${isShortTarget ? 'Ceiling Entry' : 'Entry Zone'}</label><span>$${Number(t.entry_zone_low||0).toFixed(2)} - $${Number(t.entry_zone_high||0).toFixed(2)}</span></div>
              <div class="level-col"><label>Tactical Stop</label><span style="color:var(--rose-light);">$${stop.toFixed(2)}</span></div>
              <div class="level-col"><label>Target 1</label><span style="color:var(--emerald-light);">$${t1.toFixed(2)}</span></div>
              <div class="level-col"><label>Target 2</label><span style="color:var(--cyan-glow);">$${t2.toFixed(2)}</span></div>
            </div>
            <div class="options-snippet">
              <strong>Options Plan:</strong> ${optionsText}
            </div>
          </div>
        `;
      }).join('');

      return `
        <div class="date-accordion-card ${isCollapsed ? 'collapsed' : ''}" id="date-group-${dateStr}">
          <div class="date-accordion-head" onclick="AppSwing.toggleTargetDateGroup('${dateStr}')">
            <div class="date-accordion-title">
              <span class="date-accordion-icon">▼</span>
              <span>📅 Research Date: <strong>${dateStr}</strong></span>
              ${dateStr === latestDate ? '<span class="pill green" style="font-size:10px; padding:2px 6px;">Latest</span>' : ''}
            </div>
            <div style="display:flex; align-items:center; gap:8px;">
              ${inZoneCount > 0 ? `<span class="badge in_zone" style="font-size:11px;">🎯 ${inZoneCount} In Zone</span>` : ''}
              ${stalkingCount > 0 ? `<span class="badge stalking" style="font-size:11px;">⏳ ${stalkingCount} Stalking</span>` : ''}
              <span class="pill cyan" style="font-size:11px; padding:3px 8px;">${groupTargets.length} ${groupTargets.length === 1 ? 'Target' : 'Targets'}</span>
            </div>
          </div>
          <div class="date-accordion-body">
            ${cardsHtml}
          </div>
        </div>
      `;
    }).join('');
  },

  async loadTvBoard() {
    const box = document.getElementById('tv-board');
    if (!box) return;
    try {
      const r = await fetch('/api/alerts/today-board');
      const d = await r.json();
      const rows = d.rows || [];
      const esc = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
      document.getElementById('tv-board-count').innerText = `${rows.length} names`;
      const c = d.counts || {};
      document.getElementById('tv-board-stages').innerText = `deep ${c.DEEP || 0} · local ${c.LOCAL || 0} · data ${c.DATA || 0} · queued ${c.QUEUED || 0}`;
      if (!rows.length) {
        box.innerHTML = '<div style="color:var(--text-muted); font-size:12px; padding:10px;">No TradingView alerts today.</div>';
        return;
      }
      const col = {DEEP: 'var(--green-glow, #3ddc97)', LOCAL: 'var(--cyan-glow)', DATA: '#e0b341', QUEUED: 'var(--text-muted)'};
      const status = (x) => {
        if (x.stage === 'DEEP') {
          const why = x.gate_rejected && x.gate_reason ? ` · gate: ${x.gate_reason}` : '';
          return `deep ${x.deep_verdict || '?'}${why}`;
        }
        if (x.stage === 'LOCAL') return `local ${x.triage || '?'}${x.triage_reason ? ' · ' + x.triage_reason : ''} · no deep`;
        if (x.stage === 'DATA') return 'data window only, local pending';
        return x.queue_status === 'QUEUED' ? 'queued, not researched yet' : esc(x.queue_status || 'no research');
      };
      box.innerHTML = '<table style="width:100%; font-size:12px; border-collapse:collapse;">' + rows.map((x) => {
        const t = encodeURIComponent(x.symbol);
        return `<tr style="border-top:1px solid rgba(255,255,255,0.06);">
<td style="padding:5px 8px; font-weight:700;"><a href="/research/${t}" target="_blank" rel="noopener" style="color:var(--cyan-glow); text-decoration:none;">${esc(x.symbol)}</a>${x.explore ? ' <span class="pill" title="exploration sample">EXPLORE</span>' : ''}</td>
<td style="padding:5px 8px;">${esc(x.actions.join('/'))}${x.alerts > 1 ? ' ×' + x.alerts : ''}</td>
<td style="padding:5px 8px;">${x.price != null ? '$' + Number(x.price).toFixed(2) : ''}</td>
<td style="padding:5px 8px; color:var(--text-muted);">${esc(x.strategies.join(', '))}</td>
<td style="padding:5px 8px; color:${col[x.stage]};">${esc(status(x))}</td></tr>`;
      }).join('') + '</table>';
    } catch (e) {
      box.innerHTML = '<div style="color:var(--text-muted); font-size:12px; padding:10px;">TradingView board unavailable.</div>';
    }
  },

  async loadTastytradeAlerts() {
    try {
      const data = await window.AppApi.getTastytradeAlerts();
      const container = document.getElementById('alerts-grouped-container');
      const containerMini = document.getElementById('alerts-grouped-container-mini');
      const countEl = document.getElementById('alerts-count');
      const countMini = document.getElementById('alerts-count-mini');
      const alerts = data.alerts || [];
      if (countEl) countEl.innerText = `${alerts.length} Cloud Alerts`;
      if (countMini) countMini.innerText = `${alerts.length} Active`;

      if (!container && !containerMini) return;

      if (alerts.length === 0) {
        const emptyMsg = '<div style="color:var(--text-muted); text-align:center; padding:16px;">No cloud alerts currently active on Tastytrade.</div>';
        if (container) container.innerHTML = emptyMsg;
        if (containerMini) containerMini.innerHTML = emptyMsg;
        return;
      }

      // Group alerts by symbol
      const groups = {};
      alerts.forEach(a => {
        const sym = (a.symbol || '').toUpperCase();
        if (!groups[sym]) groups[sym] = [];
        groups[sym].push(a);
      });

      const fullHtml = Object.keys(groups).sort().map(sym => {
        const alertsList = groups[sym];

        const subRows = alertsList.map(a => {
          const op = (a.operator === 'LessThanOrEqualTo' || a.operator === '<') ? '<' : '>';
          const thresh = parseFloat(a.threshold).toFixed(2);
          const exp = (a['expires-at'] || '90d Default').substring(0, 10);
          const id = a['alert-external-id'];

          const isSupport = (op === '<');
          const badgeType = isSupport ? 'buy' : 'target';
          const label = isSupport ? 'Support / Entry' : 'Resistance / Target';

          return `
            <div class="alert-sub-row">
              <div style="display:flex; align-items:center; gap:8px;">
                <span class="alert-trigger-type ${badgeType}">${label}</span>
                <span>Last ${op} <strong>$${thresh}</strong></span>
              </div>
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="color:var(--text-muted); font-size:11px;">Exp: ${exp}</span>
                <button class="btn secondary" onclick="AppSwing.openEditAlertModal('${id}', '${sym}', '${op}', ${thresh}, '${exp}')" style="padding:2px 6px; font-size:11px;" title="Edit Alert">✏️</button>
                <button class="btn danger" onclick="AppSwing.deleteAlert('${id}')" style="padding:2px 6px; font-size:11px;" title="Delete Alert">✕</button>
              </div>
            </div>
          `;
        }).join('');

        return `
          <div class="alert-group-card">
            <div class="alert-group-header">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-family:'Outfit',sans-serif; font-size:16px; font-weight:800; color:var(--cyan-glow);">${sym}</span>
                <span class="pill cyan" style="font-size:10px; padding:2px 6px;">${alertsList.length} Triggers</span>
              </div>
              <div style="display:flex; gap:6px;">
                <button class="btn secondary" onclick="AppSwing.openCreateAlertFor('${sym}')" style="padding:3px 8px; font-size:11px;">+ Add</button>
                <button class="btn danger" onclick="AppSwing.deleteGroup('${sym}')" style="padding:3px 8px; font-size:11px;">Clear All</button>
              </div>
            </div>
            <div style="display:flex; flex-direction:column; gap:6px;">
              ${subRows}
            </div>
          </div>
        `;
      }).join('');

      if (container) container.innerHTML = fullHtml;
      if (containerMini) containerMini.innerHTML = fullHtml;
    } catch (e) {
      console.error('Failed loading Tastytrade alerts', e);
    }
  },

  openCreateAlertFor(sym) {
    this.openCreateAlertModal();
    const symEl = document.getElementById('modal-alert-sym');
    if (symEl) symEl.value = sym;
  },

  async deleteGroup(sym) {
    if (!confirm(`Delete all cloud alerts for ${sym}?`)) return;
    try {
      const data = await window.AppApi.getTastytradeAlerts();
      const toDelete = (data.alerts || []).filter(a => (a.symbol || '').toUpperCase() === sym.toUpperCase());
      for (const a of toDelete) {
        await window.AppApi.deleteTastytradeAlert(a['alert-external-id']);
      }
      await this.loadTastytradeAlerts();
    } catch (e) {
      alert(`Error deleting alerts: ${e.message}`);
    }
  },

  async deleteAllAlerts() {
    if (!confirm('⚠️ Are you sure you want to delete ALL cloud alerts from Tastytrade across ALL tickers? This cannot be undone.')) return;
    try {
      if (window.AppToast) window.AppToast.show('Clearing all Tastytrade cloud alerts...', 'info');
      const res = await window.AppApi.deleteAllTastytradeAlerts();
      if (window.AppToast) window.AppToast.show(`Successfully cleared ${res.deleted_count ?? 0} alerts from Tastytrade`, 'success');
      await this.loadTastytradeAlerts();
    } catch (e) {
      alert(`Error deleting all alerts: ${e.message}`);
    }
  },

  async deleteAlert(id) {
    if (!confirm('Delete this cloud alert on Tastytrade?')) return;
    try {
      await window.AppApi.deleteTastytradeAlert(id);
      await this.loadTastytradeAlerts();
    } catch (e) {
      alert(`Error deleting alert: ${e.message}`);
    }
  },

  openCreateAlertModal() {
    document.getElementById('alert-modal-title').innerText = 'CREATE CLOUD ALERT';
    document.getElementById('modal-alert-id').value = '';
    const currentTicker = (document.getElementById('ticker-input').value || '').trim().toUpperCase() || 'WMT';
    document.getElementById('modal-alert-sym').value = currentTicker;
    document.getElementById('modal-alert-op').value = '<';
    document.getElementById('modal-alert-thresh').value = '';
    document.getElementById('modal-alert-exp').value = '2026-10-02';
    document.getElementById('alert-editor-modal').style.display = 'flex';
  },

  openEditAlertModal(id, sym, op, thresh, exp) {
    document.getElementById('alert-modal-title').innerText = `EDIT ALERT: ${sym}`;
    document.getElementById('modal-alert-id').value = id;
    document.getElementById('modal-alert-sym').value = sym;
    document.getElementById('modal-alert-op').value = op;
    document.getElementById('modal-alert-thresh').value = thresh;
    document.getElementById('modal-alert-exp').value = exp;
    document.getElementById('alert-editor-modal').style.display = 'flex';
  },

  closeAlertModal() {
    const modal = document.getElementById('alert-editor-modal');
    if (modal) modal.style.display = 'none';
  },

  async submitAlertModal() {
    const id = document.getElementById('modal-alert-id').value.trim();
    const symbol = document.getElementById('modal-alert-sym').value.trim().toUpperCase();
    const operator = document.getElementById('modal-alert-op').value;
    const threshold = parseFloat(document.getElementById('modal-alert-thresh').value);
    const expires_at = document.getElementById('modal-alert-exp').value.trim();

    if (!symbol || isNaN(threshold)) {
      return alert('Please enter valid symbol and price threshold');
    }

    try {
      if (id) {
        await window.AppApi.modifyTastytradeAlert({ alert_id: id, symbol, operator, threshold, expires_at });
      } else {
        await window.AppApi.createTastytradeAlert({ symbol, operator, threshold, expires_at });
      }
      this.closeAlertModal();
      await this.loadTastytradeAlerts();
    } catch (e) {
      alert(`Alert Error: ${e.message}`);
    }
  },

  async loadReportArchive(date = null) {
    try {
      const data = await window.AppApi.getReports(date);
      window.AppState.allReportDates = data.dates || [];
      window.AppState.currentArchiveDate = date || data.selected_date || (window.AppState.allReportDates[0] || '');
      this._allArchiveReports = (data.reports_by_date && data.reports_by_date[window.AppState.currentArchiveDate]) || [];

      const sel = document.getElementById('archive-date-select');
      if (sel) {
        sel.innerHTML = window.AppState.allReportDates.map(d => {
          const isSelected = (d === window.AppState.currentArchiveDate) ? 'selected' : '';
          const label = (data.date_labels && data.date_labels[d]) || `📅 ${d}`;
          return `<option value="${d}" ${isSelected}>${label}</option>`;
        }).join('');
      }

      this.renderArchiveReports();
    } catch (e) {
      console.error('Failed loading report archive', e);
    }
  },

  filterArchiveReports(query) {
    this._archiveSearchQuery = (query || '').trim().toLowerCase();
    this.renderArchiveReports();
  },

  renderArchiveReports() {
    const container = document.getElementById('archive-reports-list');
    const countPill = document.getElementById('archive-count');
    if (!container) return;

    let reports = this._allArchiveReports || [];
    const query = this._archiveSearchQuery;

    if (query) {
      reports = reports.filter(r => {
        const sym = (r.ticker || '').toLowerCase();
        const verd = (r.verdict || '').toLowerCase();
        const opt = (r.options_summary || '').toLowerCase();
        return sym.includes(query) || verd.includes(query) || opt.includes(query);
      });
    }

    if (countPill) {
      const isLatest = window.AppState.currentArchiveDate === ((window.AppState.allReportDates && window.AppState.allReportDates[0]) || '');
      const dateTag = isLatest ? `${window.AppState.currentArchiveDate} · Latest Session` : window.AppState.currentArchiveDate;
      countPill.innerText = query
        ? `${reports.length} / ${this._allArchiveReports.length} Reports`
        : `${reports.length} Reports (${dateTag})`;
    }

    if (reports.length === 0) {
      container.innerHTML = query
        ? `<div style="color:var(--text-muted); font-size:13px; padding:20px; text-align:center; grid-column: 1/-1;">No research dossiers match "<strong>${query}</strong>" for ${window.AppState.currentArchiveDate}.</div>`
        : `<div style="color:var(--text-muted); font-size:13px; padding:20px; text-align:center; grid-column: 1/-1;">No research dossiers found for ${window.AppState.currentArchiveDate}.</div>`;
      return;
    }

    container.innerHTML = reports.map(r => {
      const verdictStr = r.verdict || 'ANALYZED';
      const verdictClass = window.AppUtils.getVerdictBadgeClass(verdictStr);
      const optText = r.options_summary || 'Detailed strategy inside 3-model dossier.';

      let entryStr = '--';
      if (r.entry_zone && r.entry_zone.length >= 2) {
        entryStr = `$${Number(r.entry_zone[0]).toFixed(2)} - $${Number(r.entry_zone[1]).toFixed(2)}`;
      } else if (r.entry_zone && r.entry_zone.length === 1) {
        entryStr = `$${Number(r.entry_zone[0]).toFixed(2)}`;
      }

      const stopStr = (r.tactical_stop !== null && r.tactical_stop !== undefined && !isNaN(r.tactical_stop))
        ? `$${Number(r.tactical_stop).toFixed(2)}`
        : '--';
      const t1Str = (r.target_1 !== null && r.target_1 !== undefined && !isNaN(r.target_1))
        ? `$${Number(r.target_1).toFixed(2)}`
        : '--';
      const t2Str = (r.target_2 !== null && r.target_2 !== undefined && !isNaN(r.target_2))
        ? `$${Number(r.target_2).toFixed(2)}`
        : '--';

      // Format research execution time
      let timeStr = '';
      if (r.researched_at) {
        try {
          const dt = new Date(r.researched_at);
          const now = new Date();
          const diffMs = now - dt;
          const diffHours = Math.floor(diffMs / 3600000);
          const timeH = dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
          if (diffHours < 24 && dt.getDate() === now.getDate()) {
            timeStr = `⚡ Run Today ${timeH}${diffHours > 0 ? ` (${diffHours}h ago)` : ''}`;
          } else if (diffHours < 48) {
            timeStr = `📅 Yesterday ${timeH}`;
          } else {
            timeStr = `📅 ${r.date}`;
          }
        } catch (e) {}
      }

      return `
        <div class="target-card">
          <div class="target-header">
            <div class="target-sym">
              <span style="color:var(--cyan-glow); font-weight:800; font-size:15px; font-family:var(--font-mono);">${r.ticker}</span>
              <span class="badge ${verdictClass}">${verdictStr}</span>
              ${timeStr ? `<span style="font-size:11px; color:var(--text-muted); font-family:var(--font-mono); font-weight:600; margin-left:6px;">${timeStr}</span>` : ''}
            </div>
            <button class="btn secondary" onclick="AppSwing.openReportModal('${r.date}', '${r.ticker}')" style="padding:5px 12px; font-size:12px;">📑 Open Dossier</button>
          </div>

          <div class="options-snippet">
            <strong>Strategy:</strong> ${optText}
          </div>

          <div class="levels-row">
            <div class="level-col"><label>Entry Zone</label><span style="font-weight:700; color:var(--text-main); font-family:var(--font-mono);">${entryStr}</span></div>
            <div class="level-col"><label>Tactical Stop</label><span style="color:var(--rose-light); font-weight:700; font-family:var(--font-mono);">${stopStr}</span></div>
            <div class="level-col"><label>Target 1</label><span style="color:var(--emerald-light); font-weight:700; font-family:var(--font-mono);">${t1Str}</span></div>
            <div class="level-col"><label>Target 2</label><span style="color:var(--cyan-glow); font-weight:700; font-family:var(--font-mono);">${t2Str}</span></div>
          </div>
        </div>
      `;
    }).join('');
  },

  changeArchiveDate(date) {
    this.loadReportArchive(date);
  },

  stepArchiveDate(step) {
    const dates = window.AppState.allReportDates || [];
    if (dates.length === 0) return;
    let idx = dates.indexOf(window.AppState.currentArchiveDate);
    if (idx === -1) idx = 0;
    let newIdx = idx - step;
    if (newIdx < 0) newIdx = 0;
    if (newIdx >= dates.length) newIdx = dates.length - 1;
    this.loadReportArchive(dates[newIdx]);
  },

  async openPlanExecution(ticker, date) {
    if (!ticker) return;
    const sym = ticker.toUpperCase().trim();
    await this.openReportModal(date, sym, 'plan');
    this.togglePositionsPane(false);
    const drawer = document.getElementById('modal-copilot-drawer');
    if (drawer) {
      drawer.style.display = 'flex';
      try {
        drawer.scrollIntoView({ behavior: 'smooth', inline: 'end', block: 'nearest' });
      } catch (e) {}
    }
    const chat = window.AppState.activeChats ? window.AppState.activeChats.find(c => (c.ticker || '').toUpperCase().trim() === sym) : null;
    const data = (chat && chat.reportData) || window.AppState.currentReportData;
    const optPlan = (data && data.ticker === sym && data.watch_levels?.options_plan?.summary) || 'the suggested position';
    const prompt = `What is the exact execution step for $${sym} (${optPlan}) right now?`;
    if (window.AppChat && typeof window.AppChat.askModalCopilot === 'function') {
      window.AppChat.askModalCopilot(prompt, sym, date);
    } else if (window.AppChat && typeof window.AppChat.askActiveChat === 'function') {
      window.AppChat.askActiveChat(prompt);
    }
  },

  openReportModal(date, ticker, initialTab = null, evt = null) {
    // 1. Resolve event if passed or available globally
    let clickEvent = evt;
    if (!clickEvent && initialTab && typeof initialTab === 'object' && ('ctrlKey' in initialTab || 'metaKey' in initialTab || initialTab.type)) {
      clickEvent = initialTab;
      initialTab = null;
    }
    if (!clickEvent && date && typeof date === 'object' && ('ctrlKey' in date || 'metaKey' in date || date.type)) {
      clickEvent = date;
      date = null;
    }
    if (!clickEvent && typeof window !== 'undefined' && window.event) {
      clickEvent = window.event;
    }

    // 2. Normalize date and ticker
    if (date === 'undefined' || date === 'null' || date === '') date = null;
    if (ticker === 'undefined' || ticker === 'null' || ticker === '') ticker = null;

    const isDate = v => v && (String(v).includes('-') || ['latest', 'today', 'now'].includes(String(v).toLowerCase().trim()));
    if (date && !ticker) {
      if (!isDate(date)) {
        ticker = date;
        date = null;
      }
    } else if (date && ticker) {
      if (!isDate(date) && isDate(ticker)) {
        const tmp = date;
        date = ticker;
        ticker = tmp;
      }
    }
    ticker = (ticker || '').toUpperCase().trim();
    if (!ticker) return;

    // 3. Build target standalone URL
    let targetUrl = `/research/${encodeURIComponent(ticker)}`;
    if (initialTab === 'trades') {
      targetUrl += '/trades';
    } else {
      const params = [];
      if (date && isDate(date) && date !== 'latest') {
        params.push(`date=${encodeURIComponent(date)}`);
      }
      if (initialTab && initialTab !== 'trades') {
        params.push(`tab=${encodeURIComponent(initialTab)}`);
      }
      if (params.length > 0) {
        targetUrl += '?' + params.join('&');
      }
    }

    // 4. Ctrl + Click or Cmd + Click or Middle Click -> Open in a new tab
    const isNewTab = !!(clickEvent && (clickEvent.ctrlKey || clickEvent.metaKey || clickEvent.button === 1));
    const modalEl = document.getElementById('report-modal');

    if (clickEvent) {
      if (clickEvent.preventDefault) clickEvent.preventDefault();
      if (clickEvent.stopPropagation) clickEvent.stopPropagation();
      if (clickEvent.stopImmediatePropagation) clickEvent.stopImmediatePropagation();
    }

    if (isNewTab || !modalEl) {
      const win = window.open(targetUrl, '_blank');
      if (!win) {
        window.location.href = targetUrl;
      }
      return;
    }

    // Normal Click -> Open in-page modal
    return this.openReportModalLegacy(date, ticker, initialTab);
  },

  _candidateList: [],

  async initCandidateList(date = null) {
    try {
      const queryDate = (date && date !== 'latest') ? `?date=${encodeURIComponent(date)}` : '';
      const res = await fetch(`/api/reports${queryDate}`);
      if (res.ok) {
        const d = await res.json();
        const activeDate = (date && date !== 'latest') ? date : (d.selected_date || (d.dates && d.dates[0]) || '');
        const reports = (d.reports_by_date && d.reports_by_date[activeDate]) || [];
        const candidates = reports.map(r => (typeof r === 'string' ? r : (r.ticker || '')).toUpperCase()).filter(Boolean);
        if (candidates.length) {
          this._candidateList = candidates;
          this.updateCandidateNav();
          return;
        }
      }
    } catch (e) {}

    // Fallback: try /api/research/candidates
    try {
      const res = await fetch(`/api/research/candidates${date ? '?date=' + encodeURIComponent(date) : ''}`);
      if (res.ok) {
        const d = await res.json();
        if (d.candidates && d.candidates.length) {
          this._candidateList = d.candidates.map(c => String(c).toUpperCase());
          this.updateCandidateNav();
          return;
        }
      }
    } catch (e) {}

    // Fallback: use screener candidates if available
    if (this._currentScreenerCandidates && this._currentScreenerCandidates.length) {
      this._candidateList = this._currentScreenerCandidates.map(c => (c.ticker || c.symbol || '').toUpperCase()).filter(Boolean);
      this.updateCandidateNav();
    }
  },

  updateCandidateNav(currentTicker = null) {
    const sym = (currentTicker || (window.AppState ? window.AppState.activeChatTicker : '') || '').toUpperCase();
    const counterEl = document.getElementById('modal-candidate-counter');
    const prevBtn = document.getElementById('modal-btn-prev-candidate');
    const nextBtn = document.getElementById('modal-btn-next-candidate');
    if (!counterEl) return;

    if (!this._candidateList || this._candidateList.length === 0) {
      counterEl.innerText = sym || '--';
      return;
    }

    const idx = this._candidateList.indexOf(sym);
    if (idx !== -1) {
      counterEl.innerText = `${idx + 1} / ${this._candidateList.length}`;
      if (prevBtn) prevBtn.disabled = false;
      if (nextBtn) nextBtn.disabled = false;

      // Automatically prefetch adjacent candidate dossiers in background for instant switching
      if (window.AppApi && window.AppApi.prefetchReportBundle) {
        const nextSym = this._candidateList[(idx + 1) % this._candidateList.length];
        const prevSym = this._candidateList[(idx - 1 + this._candidateList.length) % this._candidateList.length];
        if (nextSym && nextSym !== sym) window.AppApi.prefetchReportBundle(null, nextSym);
        if (prevSym && prevSym !== sym && prevSym !== nextSym) window.AppApi.prefetchReportBundle(null, prevSym);
      }
    } else {
      counterEl.innerText = `${sym} (?/${this._candidateList.length})`;
    }
  },

  prevCandidate() {
    if (!this._candidateList || this._candidateList.length === 0) return;
    const sym = ((window.AppState ? window.AppState.activeChatTicker : '') || '').toUpperCase();
    let idx = this._candidateList.indexOf(sym);
    if (idx <= 0) idx = this._candidateList.length - 1;
    else idx--;
    const target = this._candidateList[idx];
    if (target) {
      this.openReportModal(null, target);
    }
  },

  nextCandidate() {
    if (!this._candidateList || this._candidateList.length === 0) return;
    const sym = ((window.AppState ? window.AppState.activeChatTicker : '') || '').toUpperCase();
    let idx = this._candidateList.indexOf(sym);
    if (idx === -1 || idx >= this._candidateList.length - 1) idx = 0;
    else idx++;
    const target = this._candidateList[idx];
    if (target) {
      this.openReportModal(null, target);
    }
  },

  handleTickerClick(evt, ticker, date = null, initialTab = null) {
    if (evt) {
      if (evt.stopPropagation) evt.stopPropagation();
      if (evt.preventDefault) evt.preventDefault();
    }
    return this.openReportModal(date, ticker, initialTab, evt);
  },

  async openReportModalLegacy(date, ticker, initialTab = null) {
    if (date === 'undefined' || date === 'null' || date === '') date = null;
    if (ticker === 'undefined' || ticker === 'null' || ticker === '') ticker = null;

    const isDate = v => v && (String(v).includes('-') || ['latest', 'today', 'now'].includes(String(v).toLowerCase().trim()));
    if (date && !ticker) {
      if (!isDate(date)) {
        ticker = date;
        date = null;
      }
    } else if (date && ticker) {
      if (!isDate(date) && isDate(ticker)) {
        const tmp = date;
        date = ticker;
        ticker = tmp;
      }
    }
    ticker = (ticker || '').toUpperCase().trim();
    if (!ticker) return;

    if (!window.AppState.activeChats) window.AppState.activeChats = [];
    const maxChats = window.AppState.maxActiveChats || 3;

    // 1. If ticker is already open in activeChats
    const existingIdx = window.AppState.activeChats.findIndex(c => c.ticker === ticker);
    if (existingIdx !== -1) {
      const existing = window.AppState.activeChats[existingIdx];
      if (date && date !== 'latest' && existing.date !== date) {
        // Different archive date requested for existing ticker, will fetch below
      } else {
        if (initialTab) existing.activeTab = initialTab;
        this.switchToChat(ticker, initialTab);
        return;
      }
    }

    // 2. Prepare modal UI
    const modal = document.getElementById('report-modal');
    if (!modal) return;
    if (modal.classList.contains('collapsed') || modal.classList.contains('minimized')) {
      this.restoreReportModal();
    }
    modal.style.display = 'flex';
    const dock = document.getElementById('minimized-dossier-dock');
    if (dock) dock.style.display = 'none';

    document.getElementById('modal-ticker-title').innerText = `${ticker} RESEARCH REPORT (${date || 'Latest'})`;
    const pulse = document.getElementById('modal-minimized-pulse');
    if (pulse) pulse.style.display = 'none';
    const bodyEl = document.getElementById('modal-body');
    if (bodyEl) bodyEl.innerHTML = `<div style="padding:40px; text-align:center;">⏳ Loading dossier for <strong>${ticker}</strong>...</div>`;

    try {
      const reqDate = date || (window.AppState ? window.AppState.currentArchiveDate : null) || 'latest';
      const data = await window.AppApi.getReportBundle(reqDate, ticker);
      data.ticker = ticker;
      const actualDate = data.date || reqDate;
      data.date = actualDate;

      // 3. Manage activeChats array (CAPPED AT 3 MAX)
      if (!window.AppState.activeChats) window.AppState.activeChats = [];
      const chatIndex = window.AppState.activeChats.findIndex(c => c.ticker === ticker);

      const effectiveDefaultTab = initialTab || (data && data.default_tab) || (data && data.has_deep_research ? 'arb' : 'local');

      if (chatIndex !== -1) {
        window.AppState.activeChats[chatIndex].date = actualDate;
        window.AppState.activeChats[chatIndex].reportData = data;
        let currentTab = initialTab || window.AppState.activeChats[chatIndex].activeTab || effectiveDefaultTab;
        if (currentTab === 'arb' && data && !data.has_deep_research && data.has_local_dossier) {
          currentTab = 'local';
        } else if (currentTab === 'local' && data && !data.has_local_dossier && data.has_deep_research) {
          currentTab = 'arb';
        }
        window.AppState.activeChats[chatIndex].activeTab = currentTab;
        window.AppState.activeChats[chatIndex].lastAccessed = Date.now();
      } else {
        // Enforce max 3 chats limit
        if (window.AppState.activeChats.length >= maxChats) {
          // Find an inactive chat (not currently focused) to evict
          let evictIdx = window.AppState.activeChats.findIndex(c => c.ticker !== window.AppState.activeChatTicker);
          if (evictIdx === -1) evictIdx = 0;
          const evicted = window.AppState.activeChats.splice(evictIdx, 1)[0];
          console.log(`[Multi-Chat] Max 3 chats reached: replaced ${evicted?.ticker} with ${ticker}`);
        }

        window.AppState.activeChats.push({
          ticker: ticker,
          date: actualDate,
          reportData: data,
          activeTab: effectiveDefaultTab,
          draftInput: '',
          lastAccessed: Date.now()
        });
      }

      // 4. Switch to this chat
      this.switchToChat(ticker, effectiveDefaultTab);

    } catch (e) {
      if (bodyEl) bodyEl.innerText = `Failed loading report for ${ticker}: ${e.message}`;
    }
  },

  switchToChat(ticker, initialTab = null) {
    ticker = (ticker || '').toUpperCase().trim();
    if (!window.AppState.activeChats || window.AppState.activeChats.length === 0) return;

    const chat = window.AppState.activeChats.find(c => c.ticker === ticker) || window.AppState.activeChats[0];
    if (!chat) return;

    // Preserve draft input for the previous active chat
    const currentInput = document.getElementById('modal-chat-input');
    if (currentInput && window.AppState.activeChatTicker && window.AppState.activeChatTicker !== chat.ticker) {
      const prev = window.AppState.activeChats.find(c => c.ticker === window.AppState.activeChatTicker);
      if (prev) prev.draftInput = currentInput.value;
    }

    // Set active chat and sync all focus state
    window.AppState.activeChatTicker = chat.ticker;
    window.AppState.currentReportData = chat.reportData;
    if (window.AppChat) window.AppChat.setRevChatFocus(chat.ticker);
    const tickerInput = document.getElementById('ticker-input');
    if (tickerInput) tickerInput.value = chat.ticker;
    chat.lastAccessed = Date.now();
    if (initialTab) chat.activeTab = initialTab;

    const data = chat.reportData;
    const actualDate = chat.date;

    const modal = document.getElementById('report-modal');
    if (modal && modal.style.display === 'none') {
      modal.style.display = 'flex';
    }

    // Update modal title
    const titleEl = document.getElementById('modal-ticker-title');
    if (titleEl) {
      titleEl.innerText = `${chat.ticker} RESEARCH REPORT (${actualDate || 'Active'})`;
    }

    // Update Direct URL button link
    const directUrlBtn = document.getElementById('btn-modal-direct-url');
    if (directUrlBtn) {
      directUrlBtn.href = `/research/${chat.ticker}`;
      directUrlBtn.title = `Open standalone /research/${chat.ticker} in a new tab`;
    }

    if (!this._candidateList || !this._candidateList.length) {
      this.initCandidateList(actualDate);
    } else {
      this.updateCandidateNav(chat.ticker);
    }

    if (window.AppChat && typeof window.AppChat.updateSidebarFocusBadge === 'function') {
      window.AppChat.updateSidebarFocusBadge(chat.ticker);
    }

    // Render Suggested Positions Pane for this stock
    this.renderSuggestedPositionsPane(data);

    // Populate Date Switcher dropdown
    const dateSelect = document.getElementById('modal-report-date-select');
    const histCountEl = document.getElementById('modal-hist-count');
    const dates = (data && data.available_dates) ? data.available_dates : [actualDate];
    if (histCountEl) histCountEl.innerText = dates.length;
    this.updateModalTradesCount(chat.ticker);

    if (dateSelect) {
      dateSelect.innerHTML = dates.map(d => {
        const isSel = (d === actualDate) ? 'selected' : '';
        const matchItem = ((data && data.historical_timeline) || []).find(x => x.date === d);
        const spotLabel = (matchItem && matchItem.spot) ? ` ($${Number(matchItem.spot).toFixed(2)})` : '';
        return `<option value="${d}" ${isSel}>${d}${spotLabel}</option>`;
      }).join('');
    }

    // Switch to active dossier tab
    let activeTab = initialTab || chat.activeTab || (data && data.default_tab) || (data && data.has_deep_research ? 'arb' : 'local') || window.AppState.activeDossierTab || 'local';
    if (activeTab === 'arb' && data && !data.has_deep_research && data.has_local_dossier) {
      activeTab = 'local';
    } else if (activeTab === 'local' && data && !data.has_local_dossier && data.has_deep_research) {
      activeTab = 'arb';
    }
    chat.activeTab = activeTab;
    this.switchDossierTab(activeTab);

    // Refresh live price & poll for this ticker
    this.refreshModalLivePrice(chat.ticker, data ? data.live_price : null);
    if (this._modalLivePricePollTimer) clearInterval(this._modalLivePricePollTimer);
    this._modalLivePricePollTimer = setInterval(() => {
      const m = document.getElementById('report-modal');
      if (m && m.style.display !== 'none') {
        this.refreshModalLivePrice();
      } else {
        clearInterval(this._modalLivePricePollTimer);
        this._modalLivePricePollTimer = null;
      }
    }, 15000);

    // Render multi-chat tabs across modal and floating drawer
    this.renderActiveChatTabs();

    // Restore or initialize Copilot chat thread
    if (window.AppChat) {
      window.AppChat.initModalChatForTicker(chat.ticker, actualDate);
      if (currentInput) {
        currentInput.value = chat.draftInput || '';
      }
      if (typeof window.AppChat.updateModalSendButtonState === 'function') {
        window.AppChat.updateModalSendButtonState();
      }
    }
  },

  closeActiveChatTab(ticker, event) {
    if (event) event.stopPropagation();
    ticker = (ticker || '').toUpperCase().trim();
    if (window.AppChat && typeof window.AppChat.stopModalCopilotStream === 'function') {
      window.AppChat.stopModalCopilotStream(ticker);
    }
    if (!window.AppState.activeChats) return;

    const idx = window.AppState.activeChats.findIndex(c => c.ticker === ticker);
    if (idx === -1) return;

    const wasActive = (window.AppState.activeChatTicker === ticker);
    window.AppState.activeChats.splice(idx, 1);

    if (window.AppState.activeChats.length === 0) {
      window.AppState.activeChatTicker = '';
      this.closeReportModal();
    } else {
      if (wasActive) {
        const nextChat = window.AppState.activeChats[Math.min(idx, window.AppState.activeChats.length - 1)];
        this.switchToChat(nextChat.ticker);
      } else {
        this.renderActiveChatTabs();
      }
    }
  },

  renderActiveChatTabs() {
    const containers = [
      document.getElementById('modal-active-chat-tabs'),
      document.getElementById('modal-copilot-active-tabs')
    ];

    const activeChats = window.AppState.activeChats || [];
    const currentTicker = window.AppState.activeChatTicker || '';
    const maxChats = window.AppState.maxActiveChats || 3;

    containers.forEach(cont => {
      if (!cont) return;
      if (activeChats.length === 0) {
        cont.innerHTML = '';
        return;
      }

      let tabsHtml = activeChats.map(c => {
        const isActive = (c.ticker === currentTicker);
        return `
          <div class="chat-tab ${isActive ? 'active' : ''}" onclick="AppSwing.switchToChat('${c.ticker}')" title="${c.ticker} (${c.date}) - Click to switch chat">
            <span class="chat-tab-icon">💬</span>
            <span class="chat-tab-label">$${c.ticker}</span>
            <button class="chat-tab-close" onclick="AppSwing.closeActiveChatTab('${c.ticker}', event)" title="Close $${c.ticker} chat">✕</button>
          </div>
        `;
      }).join('');

      tabsHtml += `
        <span class="chat-tab-count" title="Active chats (max ${maxChats})">${activeChats.length}/${maxChats}</span>
      `;

      cont.innerHTML = tabsHtml;
    });
  },

  handleModalHeaderClick(event) {
    const modal = document.getElementById('report-modal');
    if (!modal) return;
    if (modal.classList.contains('collapsed')) {
      // If user clicked an action button or tab close, do not intercept
      if (event.target.closest('.modal-window-actions') || event.target.closest('.chat-tab-close')) {
        return;
      }
      this.restoreReportModal(event);
    }
  },

  togglePositionsPane(forceState = null) {
    const pane = document.getElementById('modal-positions-pane');
    const btn = document.getElementById('btn-toggle-positions-pane');
    if (!pane) return;

    const shouldShow = (forceState !== null) ? !!forceState : (pane.style.display === 'none');
    pane.style.display = shouldShow ? 'flex' : 'none';
    window.AppState.showPositionsPane = shouldShow;

    if (btn) {
      if (shouldShow) {
        btn.style.color = '#059669';
        btn.style.borderColor = '#059669';
        btn.style.background = 'rgba(5, 150, 105, 0.12)';
      } else {
        btn.style.color = 'var(--text-muted)';
        btn.style.borderColor = 'var(--border)';
        btn.style.background = 'transparent';
      }
    }
  },

  async syncTastytradeAlertsForCurrentDossier(event) {
    if (event) event.stopPropagation();
    const ticker = window.AppState.activeChatTicker || (window.AppState.currentReportData ? window.AppState.currentReportData.ticker : null);
    if (!ticker) {
      if (window.AppUtils && window.AppUtils.showToast) {
        window.AppUtils.showToast('⚠️ No active ticker selected in dossier', 'warning');
      } else {
        alert('No active ticker selected in dossier');
      }
      return;
    }
    const date = (window.AppState.currentReportData ? window.AppState.currentReportData.date : null) || (window.AppState ? window.AppState.currentArchiveDate : null);

    // UI Loading state across all sync buttons
    const btnHeader = document.getElementById('btn-modal-sync-tt');
    const btnPane = document.getElementById('btn-pane-sync-tt');
    const origHeaderText = btnHeader ? btnHeader.innerHTML : '';
    const origPaneText = btnPane ? btnPane.innerHTML : '';
    if (btnHeader) { btnHeader.disabled = true; btnHeader.innerHTML = '⏳ Syncing...'; }
    if (btnPane) { btnPane.disabled = true; btnPane.innerHTML = '⏳ Registering alerts...'; }

    try {
      const res = await fetch('/api/tastytrade-alerts/sync-ticker', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ticker: ticker, date: date }),
      });
      const data = await res.json();
      if (!res.ok || !data.success) {
        throw new Error(data.detail || data.error || 'Failed to sync Tastytrade alerts');
      }

      if (window.AppUtils && window.AppUtils.showToast) {
        window.AppUtils.showToast(`✅ Tastytrade cloud quote alerts registered for $${ticker}!`, 'success');
      }
      if (btnHeader) { btnHeader.innerHTML = '✅ TT Alerts Set'; }
      if (btnPane) { btnPane.innerHTML = '✅ Tastytrade Alerts Set'; }
      setTimeout(() => {
        if (btnHeader) { btnHeader.disabled = false; btnHeader.innerHTML = origHeaderText; }
        if (btnPane) { btnPane.disabled = false; btnPane.innerHTML = origPaneText; }
      }, 4000);
    } catch (e) {
      console.error(`[Tastytrade] Failed to sync alerts for ${ticker}:`, e);
      if (window.AppUtils && window.AppUtils.showToast) {
        window.AppUtils.showToast(`❌ Error: ${e.message}`, 'error');
      } else {
        alert(`Failed to set Tastytrade alerts: ${e.message}`);
      }
      if (btnHeader) { btnHeader.disabled = false; btnHeader.innerHTML = origHeaderText; }
      if (btnPane) { btnPane.disabled = false; btnPane.innerHTML = origPaneText; }
    }
  },

  async fetchLiveOptionSpread(ticker, optPlan) {
    if (!ticker || !optPlan || !optPlan.expiration || !optPlan.short_strike || !optPlan.long_strike) return;
    try {
      const url = `/api/options/spread-calc?ticker=${encodeURIComponent(ticker)}&expiration=${encodeURIComponent(optPlan.expiration)}&short_strike=${optPlan.short_strike}&long_strike=${optPlan.long_strike}&structure=${encodeURIComponent(optPlan.structure || 'BULL_PUT_SPREAD')}`;
      const res = await fetch(url);
      const data = await res.json();
      if (!data || !data.success) return;

      const optDebit = document.getElementById('pane-opt-debit');
      const optLoss = document.getElementById('pane-opt-loss');
      const optProfit = document.getElementById('pane-opt-profit');
      const optSummary = document.getElementById('pane-opt-summary');

      const isCredit = data.pricing_type === 'CREDIT';
      const label = isCredit ? 'Live Credit' : 'Live Debit';

      if (optDebit) {
        optDebit.innerHTML = `
          <div style="font-weight:800; color:var(--cyan-glow);">${label}: $${data.live_mid.toFixed(2)}</div>
          <div style="font-size:9px; color:var(--text-muted); margin-top:2px;">Nat: $${data.live_natural.toFixed(2)} | Plan: ~$${Number(optPlan.target_debit || (optPlan.max_profit ? optPlan.max_profit / 100 : 0) || 0).toFixed(2)}</div>
        `;
      }
      if (optLoss) {
        optLoss.innerHTML = `
          <div style="font-weight:800; color:var(--rose);">$${Math.round(data.live_max_loss).toLocaleString()}</div>
          <div style="font-size:9px; color:var(--text-muted); margin-top:2px;">Plan: $${Math.round(optPlan.max_loss || 0).toLocaleString()}</div>
        `;
      }
      if (optProfit) {
        optProfit.innerHTML = `
          <div style="font-weight:800; color:var(--emerald);">$${Math.round(data.live_max_profit).toLocaleString()}</div>
          <div style="font-size:9px; color:var(--text-muted); margin-top:2px;">Plan: $${Math.round(optPlan.max_profit || 0).toLocaleString()}</div>
        `;
      }
      if (optSummary) {
        const shortLeg = data.short_leg;
        const longLeg = data.long_leg;
        const shortLegStr = `$${shortLeg.strike} (Bid $${shortLeg.bid} / Ask $${shortLeg.ask})`;
        const longLegStr = `$${longLeg.strike} (Bid $${longLeg.bid} / Ask $${longLeg.ask})`;
        optSummary.innerHTML = `
          <div style="margin-bottom:6px;">${optPlan.summary || ''}</div>
          <div style="padding:5px 8px; background:rgba(6,182,212,0.09); border-left:3px solid var(--cyan-glow); border-radius:4px; font-size:10.5px; color:var(--cyan-glow); font-family:'JetBrains Mono',monospace;">
            ⚡ <strong>LIVE SCHWAB:</strong> Mid: $${data.live_mid.toFixed(2)} | Nat: $${data.live_natural.toFixed(2)}<br>
            <span style="opacity:0.85; font-size:9.5px;">Short ${shortLegStr} · Long ${longLegStr}</span>
          </div>
        `;
      }
    } catch (e) {
      console.debug('Live option spread calc skipped:', e);
    }
  },

  renderSuggestedPositionsPane(data) {
    const pane = document.getElementById('modal-positions-pane');
    if (!pane) return;
    const wl = data ? data.watch_levels : null;
    if (!wl) {
      this.togglePositionsPane(false);
      return;
    }

    // Show pane by default if user hasn't explicitly closed it
    const shouldShow = window.AppState.showPositionsPane !== false;
    this.togglePositionsPane(shouldShow);

    // 0. Active Position Banner cleanup
    let posBanner = document.getElementById('pane-active-position-banner');
    if (posBanner) {
      posBanner.style.display = 'none';
    }

    // 1. Verdict & Status
    const vBadge = document.getElementById('pane-verdict-badge');
    const verdict = (wl.verdict || 'ENTER').toUpperCase();
    if (vBadge) {
      vBadge.textContent = verdict;
      const vClass = (window.AppUtils && typeof window.AppUtils.getVerdictBadgeClass === 'function')
        ? window.AppUtils.getVerdictBadgeClass(verdict)
        : 'in_zone';
      vBadge.className = `badge ${vClass}`;
    }

    const stBadge = document.getElementById('pane-status-badge');
    const st = (wl.status || 'STALKING').toUpperCase();
    if (stBadge) {
      stBadge.textContent = st;
      stBadge.className = (st === 'IN_ZONE' || st === 'IN_TRADE') ? 'pill green' : (st === 'INVALIDATED' ? 'pill red' : 'pill amber');
    }

    // 2. Prices
    const spotEl = document.getElementById('pane-spot-price');
    if (spotEl) {
      spotEl.textContent = data.spot_price ? `$${Number(data.spot_price).toFixed(2)}` : '--';
    }
    const liveEl = document.getElementById('pane-live-price');
    if (liveEl) {
      liveEl.textContent = data.live_price ? `$${Number(data.live_price).toFixed(2)}` : '--';
    }

    // 3. Options Play
    const optPlan = wl.options_plan || {};
    const hasOptions = Boolean(optPlan && optPlan.structure && optPlan.structure !== 'NONE' && optPlan.structure !== 'SHARES' && optPlan.structure !== 'EQUITY_SHARES' && optPlan.structure !== 'STALK_CASH');
    const isActionable = Boolean(optPlan.actionable);
    const isExplicitlyDemoted = Boolean(!isActionable && (optPlan.structure === 'NONE' || (optPlan.summary && optPlan.summary.includes('DEMOTED'))));
    const isConditional = Boolean(!isActionable && hasOptions && !(optPlan.summary && optPlan.summary.includes('DEMOTED')));
    const isDemoted = isExplicitlyDemoted || (!hasOptions && optPlan.structure === 'NONE');

    const optAct = document.getElementById('pane-opt-actionable');
    if (optAct) {
      optAct.style.display = 'inline-block';
      if (isActionable) {
        optAct.className = 'pill green';
        optAct.textContent = 'ACTIONABLE';
      } else if (isConditional) {
        optAct.className = 'pill amber';
        optAct.textContent = '⏳ CONDITIONAL (WAITING)';
      } else if (isExplicitlyDemoted) {
        optAct.className = 'pill red';
        optAct.textContent = '⛔ DEMOTED';
      } else {
        optAct.className = 'pill blue';
        optAct.textContent = 'EQUITY SHARES';
      }
    }

    const optName = document.getElementById('pane-opt-name');
    if (optName) {
      if (hasOptions) {
        let strikeText = '';
        if (optPlan.long_strike && optPlan.short_strike) {
          strikeText = ` <span style="font-size:11px; color:var(--blue); font-weight:700;">($${optPlan.long_strike} / $${optPlan.short_strike})</span>`;
        }
        optName.innerHTML = `<span>${optPlan.structure.replace(/_/g, ' ')}</span>${strikeText}`;
      } else if (isExplicitlyDemoted) {
        optName.innerHTML = `<span style="color:var(--rose); font-weight:800;">⛔ DEMOTED</span>
          <span style="font-size:10px; color:var(--text-muted); font-weight:600;"> – Use Equity Plan</span>`;
      } else {
        optName.textContent = (optPlan.structure && optPlan.structure !== 'NONE') ? optPlan.structure.replace(/_/g, ' ') : 'EQUITY SHARES ONLY';
      }
    }

    const optSummary = document.getElementById('pane-opt-summary');
    if (optSummary) {
      const summaryText = optPlan.summary || (hasOptions ? 'Defined risk options structure.' : 'Equity shares execution plan recommended.');
      if (isExplicitlyDemoted && summaryText.includes('DEMOTED')) {
        const demotedIdx = summaryText.indexOf('[DEMOTED');
        const reason = demotedIdx >= 0 ? summaryText.slice(demotedIdx) : summaryText;
        optSummary.innerHTML = `<span style="color:var(--text-muted);">${summaryText.slice(0, demotedIdx > 0 ? demotedIdx : summaryText.length).trim()}</span>
          <span style="display:block; margin-top:4px; padding:4px 6px; background:rgba(239,68,68,0.08); border-left:2px solid var(--rose); border-radius:3px; font-size:10px; color:#f87171; font-style:italic;">${reason}</span>`;
      } else {
        optSummary.textContent = summaryText;
      }
    }

    const optExpiry = document.getElementById('pane-opt-expiry');
    if (optExpiry) {
      optExpiry.textContent = optPlan.expiration || (hasOptions ? 'See Plan' : '--');
    }

    const optDebit = document.getElementById('pane-opt-debit');
    if (optDebit) {
      if (optPlan.target_debit && Number(optPlan.target_debit) > 0) {
        optDebit.textContent = `~$${Number(optPlan.target_debit).toFixed(2)}`;
      } else if (optPlan.target_credit && Number(optPlan.target_credit) > 0) {
        optDebit.textContent = `~$${Number(optPlan.target_credit).toFixed(2)} Cr`;
      } else if (hasOptions) {
        optDebit.textContent = '--';
      } else {
        optDebit.textContent = 'N/A';
      }
    }

    const optLoss = document.getElementById('pane-opt-loss');
    if (optLoss) {
      if (optPlan.max_loss && Number(optPlan.max_loss) > 0) {
        optLoss.textContent = `$${Number(optPlan.max_loss).toLocaleString()}`;
      } else if (hasOptions) {
        optLoss.textContent = '--';
      } else {
        optLoss.textContent = 'N/A';
      }
    }

    const optProfit = document.getElementById('pane-opt-profit');
    if (optProfit) {
      if (optPlan.max_profit && Number(optPlan.max_profit) > 0) {
        optProfit.textContent = `$${Number(optPlan.max_profit).toLocaleString()}`;
      } else if (hasOptions) {
        optProfit.textContent = '--';
      } else {
        optProfit.textContent = 'N/A';
      }
    }

    // Trigger live mathematical options calculation from Schwab
    if (data && data.ticker && optPlan && optPlan.expiration && optPlan.short_strike && optPlan.long_strike) {
      this.fetchLiveOptionSpread(data.ticker, optPlan);
    }

    // 4. Equity Execution Plan
    const shPlan = wl.shares_plan || {};
    const eqSide = document.getElementById('pane-eq-side');
    if (eqSide) {
      eqSide.textContent = (shPlan.side || 'LONG').toUpperCase();
    }

    const eqLimit = document.getElementById('pane-eq-limit');
    if (eqLimit) {
      const low = shPlan.entry_zone_low ? `$${Number(shPlan.entry_zone_low).toFixed(2)}` : '--';
      const high = shPlan.entry_zone_high ? `$${Number(shPlan.entry_zone_high).toFixed(2)}` : '--';
      eqLimit.textContent = `${low} – ${high}`;
    }

    const eqStop = document.getElementById('pane-eq-stop');
    if (eqStop) {
      eqStop.textContent = shPlan.tactical_stop ? `$${Number(shPlan.tactical_stop).toFixed(2)}` : '--';
    }

    const eqBreakout = document.getElementById('pane-eq-breakout');
    if (eqBreakout) {
      eqBreakout.textContent = shPlan.breakout_level ? `$${Number(shPlan.breakout_level).toFixed(2)}` : '--';
    }

    const eqT1 = document.getElementById('pane-eq-t1');
    if (eqT1) {
      eqT1.textContent = shPlan.target_1 ? `$${Number(shPlan.target_1).toFixed(2)}` : '--';
    }

    const eqT2 = document.getElementById('pane-eq-t2');
    if (eqT2) {
      eqT2.textContent = shPlan.target_2 ? `$${Number(shPlan.target_2).toFixed(2)}` : '--';
    }

    // 5. Invalidation
    const inv = wl.invalidation || {};
    const invCond = document.getElementById('pane-inv-cond');
    if (invCond) {
      const cond = inv.condition ? inv.condition.replace(/_/g, ' ') : 'DAILY CLOSE BELOW';
      const px = inv.price_level ? `$${Number(inv.price_level).toFixed(2)}` : (shPlan.tactical_stop ? `$${Number(shPlan.tactical_stop).toFixed(2)}` : '--');
      invCond.textContent = `Invalidation: ${cond} ${px}`;
    }

    const invRat = document.getElementById('pane-inv-rationale');
    if (invRat) {
      invRat.textContent = inv.rationale || 'Sustained breach terminates trade posture.';
    }

    // Ensure options card and equity card are both fully visible
    const paneBody = document.getElementById('modal-positions-pane-content');
    const optCard = document.getElementById('pane-card-options');
    const eqCard = document.getElementById('pane-card-equity');
    if (paneBody && optCard && eqCard) {
      // ALWAYS keep options card visible so user can review the options thesis
      optCard.style.display = 'block';
      optCard.style.opacity = '';
      optCard.style.borderLeft = '';
      optCard.style.background = '';

      // Clean up previous banner
      const existingBanner = document.getElementById('pane-demoted-banner');
      if (existingBanner) existingBanner.remove();

      if (isExplicitlyDemoted || !hasOptions) {
        // Equity card elevated as primary, options card below
        paneBody.insertBefore(eqCard, optCard);
        const banner = document.createElement('div');
        banner.id = 'pane-demoted-banner';
        banner.style.cssText = 'background:rgba(5,150,105,0.08); border:1px solid rgba(5,150,105,0.3); border-radius:6px; padding:6px 10px; font-size:10.5px; font-weight:700; color:#059669; display:flex; align-items:center; gap:6px;';
        banner.innerHTML = `<span style="font-size:13px;">📊</span> ${!hasOptions ? 'EQUITY PLAN IS PRIMARY — Shares execution recommended' : 'EQUITY PLAN IS PRIMARY — Options structure demoted'}`;
        paneBody.insertBefore(banner, eqCard);
      } else {
        // Options structure is available (actionable or conditional stalk)
        paneBody.insertBefore(optCard, eqCard);
      }
    }
  },

  renderSuggestedPositionsFullTab(data, container) {
    const wl = data ? data.watch_levels : null;
    const ticker = data.ticker || 'STOCK';
    const date = data.date || '';
    if (!wl) {
      container.innerHTML = `
        <div style="padding:40px; text-align:center; color:var(--text-muted);">
          <div style="font-size:28px; margin-bottom:10px;">📋</div>
          <div style="font-size:14px; font-weight:700;">No structured suggested positions found for ${ticker} on ${date}.</div>
          <div style="font-size:12px; margin-top:6px;">Check the Senior PM Arbitration and Model A tabs for narrative execution notes.</div>
        </div>
      `;
      return;
    }

    const verdict = (wl.verdict || 'ENTER').toUpperCase();
    const conv = (wl.trade_state && wl.trade_state.label) || '--';
    const status = (wl.status || 'STALKING').toUpperCase();
    const statusClass = (status === 'IN_ZONE' || status === 'IN_TRADE') ? 'pill green' : (status === 'INVALIDATED' ? 'pill red' : 'pill amber');
    const optPlan = wl.options_plan || {};
    const shPlan = wl.shares_plan || {};
    const inv = wl.invalidation || {};
    const hasOptions = Boolean(optPlan && optPlan.structure && optPlan.structure !== 'NONE' && optPlan.structure !== 'SHARES' && optPlan.structure !== 'EQUITY_SHARES' && optPlan.structure !== 'STALK_CASH');
    const isActionable = Boolean(optPlan.actionable);
    const isExplicitlyDemoted = Boolean(!isActionable && (optPlan.structure === 'NONE' || (optPlan.summary && optPlan.summary.includes('DEMOTED'))));
    const isConditional = Boolean(!isActionable && hasOptions && !(optPlan.summary && optPlan.summary.includes('DEMOTED')));
    const isDemoted = isExplicitlyDemoted || (!hasOptions && optPlan.structure === 'NONE');

    const livePx = data.live_price ? `$${Number(data.live_price).toFixed(2)}` : '--';
    const spotPx = data.spot_price ? `$${Number(data.spot_price).toFixed(2)}` : '--';

    const gateRejected = Boolean(wl.level_gate_rejected);
    const gateReasons = wl.gate_reasons || [];

    let graphHtml = '';
    if (window.TradeLevelGraph && typeof window.TradeLevelGraph.renderLevelGraphHtml === 'function') {
      graphHtml = window.TradeLevelGraph.renderLevelGraphHtml(data);
    }

    container.innerHTML = `
      <div style="padding:22px; max-width:1050px; margin:0 auto; font-family:'Outfit',sans-serif;">
        <!-- Visual Trade Level Graph & P&L Map -->
        ${graphHtml}

        ${gateRejected ? `
        <div style="background:rgba(217,119,6,0.10); border:1px solid rgba(217,119,6,0.45); border-radius:8px; padding:10px 16px; margin-bottom:16px; display:flex; align-items:flex-start; gap:10px;">
          <span style="font-size:20px; line-height:1;">⚠️</span>
          <div>
            <div style="font-size:12.5px; font-weight:800; color:#d97706; margin-bottom:2px;">PM LEVEL GATE REJECTED — Display Only</div>
            <div style="font-size:11.5px; color:var(--text-muted); line-height:1.5;">
              These levels did not pass the strict PM stop/geometry gate and are <strong>not registered</strong> in the watch DB or Tastytrade alerts.
              The thesis is still valid for research purposes.
            </div>
            ${gateReasons.length > 0 ? `<div style="margin-top:6px; font-size:10.5px; font-family:var(--font-mono); color:var(--amber);">${gateReasons.map(r => '• ' + r).join('<br>')}</div>` : ''}
          </div>
        </div>` : ''}
        <!-- Card Header -->
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:20px; padding-bottom:16px; border-bottom:1px solid var(--border);">
          <div>
            <div style="display:flex; align-items:center; gap:8px;">
              <span style="font-size:20px; font-weight:800; color:var(--text-main);">$${ticker} SUGGESTED TRADE PLAN</span>
              <span class="badge in_zone" style="font-size:12px; font-weight:800; padding:2px 8px;">${verdict}</span>
              <span class="${statusClass}" style="font-size:11px; font-weight:800; padding:2px 8px;">${status}</span>
              <span style="font-size:12px; color:var(--text-muted); font-weight:600;">State: <strong>${conv}</strong></span>
              ${gateRejected ? `<span class="badge" style="border-color:rgba(217,119,6,0.6); color:#d97706; font-size:10px; font-weight:800;">⚠️ GATE REJECTED</span>` : ''}
            </div>
            <div style="font-size:12px; color:var(--text-muted); margin-top:4px;">
              Report Date: <strong>${date}</strong> • Spot at Report: <strong>${spotPx}</strong> • Live Price: <strong style="color:#059669;">${livePx}</strong>
            </div>
          </div>
          <div style="display:flex; gap:8px; align-items:center;">
            <button class="btn" onclick="${gateRejected ? '' : 'AppSwing.syncTastytradeAlertsForCurrentDossier(event)'}" style="padding:6px 14px; font-size:12px; font-weight:800; background:${gateRejected ? 'rgba(100,100,100,0.3)' : 'linear-gradient(135deg, #0284c7 0%, #0369a1 100%)'}; color:${gateRejected ? 'var(--text-muted)' : '#fff'}; border:1px solid ${gateRejected ? 'var(--border)' : '#38bdf8'}; cursor:${gateRejected ? 'not-allowed' : 'pointer'}; display:inline-flex; align-items:center; gap:6px; opacity:${gateRejected ? '0.5' : '1'};" title="${gateRejected ? 'Gate rejected — levels not registered. Run fresh deep research to generate actionable levels.' : 'Register Entry, Stop, and Target cloud quote alerts with Tastytrade for this reviewed trade plan'}" ${gateRejected ? 'disabled' : ''}>
              📲 Set Tastytrade Alerts
            </button>
            <button class="btn" onclick="AppSwing.askCopilotExecutionPlan(event)" style="padding:6px 14px; font-size:12px; font-weight:800; background:#059669; color:#fff; border-color:#059669; cursor:pointer;">
              ⚡ Plan Execution with Copilot
            </button>
            <button class="btn secondary" onclick="AppSwing.switchDossierTab('tv')" style="padding:6px 14px; font-size:12px; font-weight:700; cursor:pointer;">
              📈 View on Live TV
            </button>
          </div>
        </div>

        <!-- Demotion / Conditional banner -->
        ${isExplicitlyDemoted ? `
        <div style="background:rgba(5,150,105,0.08); border:1px solid rgba(5,150,105,0.3); border-radius:6px; padding:8px 14px; margin-bottom:14px; display:flex; align-items:center; gap:8px; font-size:12px; font-weight:700; color:#059669;">
          <span style="font-size:16px;">📊</span>
          <div>Equity Shares Plan is the <strong>PRIMARY SUGGESTED TRADE</strong> — Options structure demoted (unscaled or unfavorable IV)</div>
        </div>
        ` : (isConditional ? `
        <div style="background:rgba(217,119,6,0.08); border:1px solid rgba(217,119,6,0.3); border-radius:6px; padding:8px 14px; margin-bottom:14px; display:flex; align-items:center; gap:8px; font-size:12px; font-weight:700; color:#d97706;">
          <span style="font-size:16px;">⏳</span>
          <div>Options Structure is <strong>CONDITIONAL (WAITING)</strong> — Defined risk spread planned for entry when price touches the entry floor limit.</div>
        </div>
        ` : '')}

        <!-- 2-Column Grid: Options Vehicle vs Equity Vehicle -->
        <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap:18px; margin-bottom:20px;">
          
          <!-- Column 1: Options Vehicle (Primary Spread) -->
          <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:18px; display:flex; flex-direction:column; justify-content:space-between;">
            <div>
              <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
                <span style="font-size:13px; font-weight:800; color:${isExplicitlyDemoted ? 'var(--rose)' : (isConditional ? '#d97706' : 'var(--blue)')}; text-transform:uppercase; letter-spacing:0.5px;">
                  🎯 Options Structure ${isExplicitlyDemoted ? '(Demoted)' : (isConditional ? '(Conditional / Stalking)' : '(Primary Vehicle)')}
                </span>
                ${isActionable ? '<span class="pill green" style="font-size:10px; font-weight:800;">ACTIONABLE</span>' : (isConditional ? '<span class="pill amber" style="font-size:10px; font-weight:800;">⏳ CONDITIONAL (WAITING)</span>' : '<span class="pill red" style="font-size:10px; font-weight:800;">NOT ACTIONABLE</span>')}
              </div>

              <div style="background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:12px; margin-bottom:14px;">
                <div style="font-family:'JetBrains Mono',monospace; font-size:14px; font-weight:800; color:var(--text-main); margin-bottom:6px;">
                  ${hasOptions ? optPlan.structure.replace(/_/g, ' ') : (isExplicitlyDemoted ? '⛔ DEMOTED / NOT ACTIONABLE' : 'EQUITY SHARES ONLY')}
                </div>
                <div style="font-size:12px; color:var(--text-muted); line-height:1.45;">
                  ${optPlan.summary || (hasOptions ? 'Defined risk options structure.' : 'Equity shares execution plan recommended. No options spread designated.')}
                </div>
              </div>

              ${isExplicitlyDemoted && optPlan.summary && optPlan.summary.includes('DEMOTED') ? `
              <div style="background:rgba(239,68,68,0.08); border:1px solid rgba(239,68,68,0.3); border-radius:6px; padding:8px 12px; margin-bottom:14px; display:flex; align-items:flex-start; gap:8px;">
                <span style="font-size:16px; flex-shrink:0;">⛔</span>
                <div>
                  <div style="font-size:11px; font-weight:800; color:#f87171; text-transform:uppercase; margin-bottom:2px;">Options Structure Demoted — Not Actionable</div>
                  <div style="font-size:10.5px; color:rgba(248,113,113,0.85); line-height:1.4;">${optPlan.summary.slice(optPlan.summary.indexOf('[DEMOTED'))}</div>
                  <div style="font-size:10px; color:var(--text-muted); margin-top:4px;">📊 Use the <strong>Equity Shares Plan</strong> or the <strong>LEAPS / Income tiers</strong> below.</div>
                </div>
              </div>
              ` : ''}

              <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; font-family:'JetBrains Mono',monospace; font-size:12px;">
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--text-muted); text-transform:uppercase; font-family:'Outfit',sans-serif;">Expiration</div>
                  <div style="font-weight:700; color:var(--text-main); margin-top:2px;">${optPlan.expiration || (hasOptions ? 'See Plan' : '--')}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--text-muted); text-transform:uppercase; font-family:'Outfit',sans-serif;">Entry Trigger</div>
                  <div style="font-weight:700; color:${(optPlan.entry_trigger && optPlan.entry_trigger !== 'NONE') ? 'var(--text-main)' : 'var(--text-muted)'}; margin-top:2px;">${(optPlan.entry_trigger && optPlan.entry_trigger !== 'NONE') ? optPlan.entry_trigger.replace(/_/g, ' ') : '— See Equity Plan'}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--text-muted); text-transform:uppercase; font-family:'Outfit',sans-serif;">Strikes (Long / Short)</div>
                  <div style="font-weight:700; color:${(optPlan.long_strike && optPlan.short_strike) ? 'var(--blue)' : 'var(--text-muted)'}; margin-top:2px;">${(optPlan.long_strike && optPlan.short_strike) ? `$${optPlan.long_strike} / $${optPlan.short_strike}` : (hasOptions ? 'At-The-Money' : 'N/A – Shares Plan')}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--text-muted); text-transform:uppercase; font-family:'Outfit',sans-serif;">Target Net Debit / Credit</div>
                  <div style="font-weight:700; color:var(--text-main); margin-top:2px;">${(optPlan.target_debit && Number(optPlan.target_debit) > 0) ? `~$${Number(optPlan.target_debit).toFixed(2)}` : ((optPlan.target_credit && Number(optPlan.target_credit) > 0) ? `~$${Number(optPlan.target_credit).toFixed(2)} Cr` : (hasOptions ? '--' : 'N/A'))}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--rose); text-transform:uppercase; font-family:'Outfit',sans-serif;">Max Risk / Loss</div>
                  <div style="font-weight:800; color:${isExplicitlyDemoted ? 'var(--text-muted)' : 'var(--rose)'}; margin-top:2px;">${(optPlan.max_loss && Number(optPlan.max_loss) > 0) ? `$${Number(optPlan.max_loss).toLocaleString()}` : (hasOptions ? '--' : 'Per Stop Loss')}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--emerald); text-transform:uppercase; font-family:'Outfit',sans-serif;">Max Profit</div>
                  <div style="font-weight:800; color:${isExplicitlyDemoted ? 'var(--text-muted)' : 'var(--emerald)'}; margin-top:2px;">${(optPlan.max_profit && Number(optPlan.max_profit) > 0) ? `$${Number(optPlan.max_profit).toLocaleString()}` : (hasOptions ? '--' : 'Per Target 1/2')}</div>
                </div>
              </div>
            </div>
          </div>

          <!-- Column 2: Equity Shares Plan -->
          <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:18px; display:flex; flex-direction:column; justify-content:space-between;">
            <div>
              <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
                <span style="font-size:13px; font-weight:800; color:var(--emerald); text-transform:uppercase; letter-spacing:0.5px;">
                  📊 Equity Shares Execution Plan ${isDemoted ? '(Primary Vehicle)' : ''}
                </span>
                <span class="pill blue" style="font-size:10px; font-weight:800;">${shPlan.side || 'LONG'}</span>
              </div>

              <div style="background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:12px; margin-bottom:14px;">
                <div style="display:flex; justify-content:space-between; align-items:center;">
                  <span style="font-size:12px; font-weight:700; color:var(--text-muted);">LIMIT ENTRY ZONE</span>
                  <span style="font-family:'JetBrains Mono',monospace; font-size:15px; font-weight:800; color:#059669;">
                    ${shPlan.entry_zone_low ? `$${Number(shPlan.entry_zone_low).toFixed(2)}` : '--'} – ${shPlan.entry_zone_high ? `$${Number(shPlan.entry_zone_high).toFixed(2)}` : '--'}
                  </span>
                </div>
              </div>

              <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; font-family:'JetBrains Mono',monospace; font-size:12px;">
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--rose); text-transform:uppercase; font-family:'Outfit',sans-serif;">Tactical Stop Loss</div>
                  <div style="font-weight:800; color:var(--rose); margin-top:2px;">${shPlan.tactical_stop ? `$${Number(shPlan.tactical_stop).toFixed(2)}` : '--'}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--blue); text-transform:uppercase; font-family:'Outfit',sans-serif;">Breakout Level</div>
                  <div style="font-weight:700; color:var(--blue); margin-top:2px;">${shPlan.breakout_level ? `$${Number(shPlan.breakout_level).toFixed(2)}` : '--'}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--emerald); text-transform:uppercase; font-family:'Outfit',sans-serif;">Target 1 (First Scale)</div>
                  <div style="font-weight:800; color:var(--emerald); margin-top:2px;">${shPlan.target_1 ? `$${Number(shPlan.target_1).toFixed(2)}` : '--'}</div>
                </div>
                <div style="background:var(--bg-surface); border:1px solid var(--border); padding:8px 10px; border-radius:6px;">
                  <div style="font-size:10px; color:var(--emerald); text-transform:uppercase; font-family:'Outfit',sans-serif;">Target 2 (Runner)</div>
                  <div style="font-weight:800; color:var(--emerald); margin-top:2px;">${shPlan.target_2 ? `$${Number(shPlan.target_2).toFixed(2)}` : '--'}</div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 3-Tiered Options Vehicle Menu (Tactical Spread vs Secular LEAPS vs Floor Income) -->
        ${(wl.options_menu && (wl.options_menu.tactical_spread || wl.options_menu.leaps || wl.options_menu.income_or_csp || wl.options_menu.covered_call)) ? `
        <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:16px; margin-bottom:20px;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
            <span style="font-size:13px; font-weight:800; color:var(--cyan-glow); text-transform:uppercase; letter-spacing:0.5px;">
              ⚡ 3-Tiered Actionable Options Menu (Multi-Duration & Capital Postures)
            </span>
            <span class="pill cyan" style="font-size:10px; font-weight:800;">LIVE TOOLS SYNERGY</span>
          </div>
          <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap:12px;">
            <!-- Tier 1: Tactical Spread -->
            <div style="background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:12px;">
              <div style="font-size:10.5px; font-weight:800; color:var(--blue); text-transform:uppercase; margin-bottom:4px;">1. Tactical Spread (30–45 DTE)</div>
              <div style="font-size:12px; font-weight:700; color:var(--text-main); font-family:'JetBrains Mono',monospace;">${wl.options_menu.tactical_spread?.summary || optPlan.summary || '30-45 DTE Defined Risk'}</div>
              <div style="font-size:11px; color:var(--text-muted); margin-top:4px;">Primary defined-risk directional play at floor support.</div>
            </div>
            <!-- Tier 2: Secular LEAPS -->
            <div style="background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:12px;">
              <div style="font-size:10.5px; font-weight:800; color:var(--emerald); text-transform:uppercase; margin-bottom:4px;">2. Secular Trend LEAPS (6–12 Mo)</div>
              <div style="font-size:12px; font-weight:700; color:var(--text-main); font-family:'JetBrains Mono',monospace;">${wl.options_menu.leaps?.summary || (wl.options_menu.leaps?.long_strike ? `$${wl.options_menu.leaps.long_strike} Deep ITM Call` : 'Delta 0.75–0.85 Secular Participation')}</div>
              <div style="font-size:11px; color:var(--text-muted); margin-top:4px;">Participate in macro trend with capped capital and low theta decay.</div>
            </div>
            <!-- Tier 3: Income / CSP -->
            <div style="background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:12px;">
              <div style="font-size:10.5px; font-weight:800; color:var(--amber); text-transform:uppercase; margin-bottom:4px;">3. Income / Covered Call Harvest</div>
              <div style="font-size:12px; font-weight:700; color:var(--text-main); font-family:'JetBrains Mono',monospace;">${(wl.options_menu.covered_call?.structure === 'COVERED_CALL' ? wl.options_menu.covered_call.summary : null) || wl.options_menu.income_or_csp?.summary || 'Covered Call / CSP at Put Wall'}</div>
              <div style="font-size:11px; color:var(--text-muted); margin-top:4px;">Yield harvest on existing shares/LEAPS, or cash-secured put at floor.</div>
            </div>
          </div>
        </div>
        ` : ''}

        <!-- Invalidation & Defense Rationale Box -->
        <div style="background:rgba(239, 68, 68, 0.04); border:1px solid rgba(239, 68, 68, 0.25); border-radius:8px; padding:14px 16px;">
          <div style="display:flex; align-items:center; gap:8px; margin-bottom:6px;">
            <span style="font-size:16px;">🛑</span>
            <span style="font-size:12.5px; font-weight:800; color:var(--rose); text-transform:uppercase; letter-spacing:0.5px;">
              Thesis Invalidation Rule: ${inv.condition ? inv.condition.replace(/_/g, ' ') : 'DAILY CLOSE BELOW'} ${inv.price_level ? `$${Number(inv.price_level).toFixed(2)}` : (shPlan.tactical_stop ? `$${Number(shPlan.tactical_stop).toFixed(2)}` : '--')}
            </span>
          </div>
          <div style="font-size:12.5px; color:var(--text-main); line-height:1.5;">
            ${inv.rationale || 'A sustained break below structural support and key volume nodes terminates this trade posture immediately.'}
          </div>
        </div>

      </div>
    `;

    if (window.TradeLevelGraph && typeof window.TradeLevelGraph.attachHandlers === 'function') {
      window.TradeLevelGraph.attachHandlers(container);
    }
  },

  askCopilotExecutionPlan(event) {
    if (event && typeof event.stopPropagation === 'function') event.stopPropagation();
    const btn = (event && (event.currentTarget || event.target)) || document.querySelector("button:has-text('Plan Execution with Copilot')") || null;
    let origHtml = '';
    if (btn) {
      origHtml = btn.innerHTML;
      btn.innerHTML = '<span>⚡</span> Opening Copilot Execution...';
      btn.style.opacity = '0.85';
    }

    // 1. Auto-collapse redundant positions side-pane so Copilot drawer is spacious & in view
    this.togglePositionsPane(false);

    // 2. Ensure Copilot drawer and resizer are visible and uncollapsed
    const drawer = document.getElementById('modal-copilot-drawer');
    const resizer = document.getElementById('modal-chat-resizer');
    const modal = document.getElementById('report-modal');

    if (modal && modal.classList.contains('collapsed')) {
      this.restoreReportModal();
    }

    if (drawer) {
      drawer.style.display = 'flex';
      if (window.AppChat && typeof window.AppChat.applyModalChatWidth === 'function') {
        const curW = parseFloat(drawer.style.width) || 420;
        if (curW < 380) window.AppChat.applyModalChatWidth(420);
      }

      // Smooth scroll drawer into view
      try {
        drawer.scrollIntoView({ behavior: 'smooth', inline: 'end', block: 'nearest' });
      } catch (e) {}

      // Flash highlight pulse on drawer
      drawer.style.transition = 'box-shadow 0.3s ease, border-color 0.3s ease';
      drawer.style.boxShadow = '0 0 25px rgba(6, 182, 212, 0.45)';
      drawer.style.borderColor = 'var(--cyan-glow)';
      setTimeout(() => {
        if (drawer) {
          drawer.style.boxShadow = '';
          drawer.style.borderColor = '';
        }
      }, 1800);
    }
    if (resizer) resizer.style.display = 'flex';

    // 3. Build execution query
    const sym = (window.AppState.activeChatTicker || (window.AppState.currentReportData && window.AppState.currentReportData.ticker) || 'STOCK').toUpperCase().trim();
    const chat = window.AppState.activeChats ? window.AppState.activeChats.find(c => (c.ticker || '').toUpperCase().trim() === sym) : null;
    const data = (chat && chat.reportData) || window.AppState.currentReportData;
    const optPlan = (data && data.ticker === sym && data.watch_levels?.options_plan?.summary) || 'the suggested position';
    const prompt = `What is the exact execution step for $${sym} (${optPlan}) right now? If the primary structure has repriced or moved, engineer 3 actionable alternative vehicles (Covered Calls/PMCC, Floor Bull Put Spread/CSP, or LEAPS/Strike Shift) using live tools.`;

    // 4. Send directly to Modal Copilot
    if (window.AppChat && typeof window.AppChat.askModalCopilot === 'function') {
      window.AppChat.askModalCopilot(prompt, sym, data?.date);
    } else if (window.AppChat && typeof window.AppChat.askActiveChat === 'function') {
      window.AppChat.askActiveChat(prompt);
    }

    // 5. Reset button text with confirmation feedback
    if (btn) {
      setTimeout(() => {
        btn.innerHTML = '<span>⚡</span> Sent to Copilot!';
        setTimeout(() => {
          btn.innerHTML = origHtml || '⚡ Plan Execution with Copilot';
          btn.style.opacity = '';
        }, 1500);
      }, 600);
    }
  },

  askIndependentCopilot(type) {
    const sym = (window.AppState.activeChatTicker || (window.AppState.currentReportData && window.AppState.currentReportData.ticker) || 'STOCK').toUpperCase().trim();
    const chat = window.AppState.activeChats ? window.AppState.activeChats.find(c => (c.ticker || '').toUpperCase().trim() === sym) : null;
    const data = (chat && chat.reportData) || window.AppState.currentReportData || {};

    // Ensure Copilot drawer and resizer are visible and uncollapsed
    const drawer = document.getElementById('modal-copilot-drawer');
    const resizer = document.getElementById('modal-chat-resizer');
    const modal = document.getElementById('report-modal');

    if (modal && modal.classList.contains('collapsed')) {
      this.restoreReportModal();
    }
    if (drawer) drawer.style.display = 'flex';
    if (resizer) resizer.style.display = 'flex';

    let prompt = '';
    if (type === 'two_pass') {
      prompt = `What is going on with ${sym} in this Model B Independent report right now? Run Pass 1: assess auction structure, live spot vs base floor, binary risk/earnings, and options volatility. In case of ANY ambiguity, ask me to clarify with options before proceeding.`;
    } else if (type === 'plan') {
      prompt = `Provide the exact execution plan for ${sym} based on the Model B report (Plan A equity limit entry / breakout trigger vs Plan B options credit spread). If ambiguous, ask for clarification first.`;
    } else {
      prompt = `Analyze the Model B Independent report for ${sym}.`;
    }

    if (window.AppChat && typeof window.AppChat.askModalCopilot === 'function') {
      window.AppChat.askModalCopilot(prompt, sym, data?.date);
    }
  },

  _tradesModalCache: {},
  _tradesModalFilter: 'all',

  async updateModalTradesCount(ticker) {
    if (!ticker) return;
    try {
      const res = await fetch(`/api/research/${encodeURIComponent(ticker)}/trades`);
      if (res.ok) {
        const data = await res.json();
        this._tradesModalCache[ticker] = data;
        const countEl = document.getElementById('modal-trades-count');
        if (countEl) countEl.innerText = data.total_trades || 0;
      }
    } catch (e) {}
  },

  _filterModalTrades(trades, filter) {
    if (!trades || !Array.isArray(trades)) return [];
    if (filter === 'schwab') {
      return trades.filter(t => t.source === 'Schwab Broker');
    } else if (filter === 'options') {
      return trades.filter(t => t.asset_type === 'OPTION' || String(t.symbol || '').includes(' '));
    } else if (filter === 'equity') {
      return trades.filter(t => (t.asset_type === 'EQUITY' || !t.asset_type) && !String(t.symbol || '').includes(' '));
    } else if (filter === 'ai') {
      return trades.filter(t => t.source !== 'Schwab Broker');
    }
    return trades;
  },

  _buildModalTradeRow(t) {
    const esc = (s) => (s === null || s === undefined) ? '' : String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const isShort = (t.side === 'SHORT' || (t.instruction && t.instruction.includes('SELL')));
    const sideText = t.instruction || (isShort ? 'SHORT' : 'LONG');
    const sideBadge = isShort
      ? `<span class="pill red" style="font-size:9.5px; padding:2px 6px; font-weight:800;">${esc(sideText)}</span>`
      : `<span class="pill green" style="font-size:9.5px; padding:2px 6px; font-weight:800;">${esc(sideText)}</span>`;

    const st = String(t.status || 'FILLED').toUpperCase();
    let stBadge = '<span class="pill green" style="font-size:9.5px; padding:2px 7px; font-weight:800;">✓ FILLED</span>';
    if (st === 'WIN') {
      stBadge = '<span class="pill green" style="font-size:9.5px; padding:2px 7px; font-weight:800; box-shadow:0 0 6px rgba(16,185,129,0.3);">🏆 WIN</span>';
    } else if (st === 'LOSS') {
      stBadge = '<span class="pill red" style="font-size:9.5px; padding:2px 7px; font-weight:800;">🛑 LOSS</span>';
    } else if (st === 'CLOSED') {
      stBadge = '<span class="pill" style="font-size:9.5px; padding:2px 6px; font-weight:700;">✓ CLOSED</span>';
    }

    const isSchwab = (t.source === 'Schwab Broker');
    const isOption = (t.asset_type === 'OPTION' || String(t.symbol || '').includes(' '));
    const assetBadge = isOption
      ? '<span class="pill purple" style="font-size:9px; padding:1px 5px; font-weight:700;">OPTION</span>'
      : (isSchwab ? '<span class="pill cyan" style="font-size:9px; padding:1px 5px; font-weight:700;">EQUITY</span>' : '<span class="pill emerald" style="font-size:9px; padding:1px 5px; font-weight:700;">SWING</span>');

    let notionalOrPnlHtml = '<span style="color:var(--text-muted);">--</span>';
    if (t.r_net !== undefined && t.r_net !== null) {
      const rVal = Number(t.r_net);
      const rCol = rVal >= 0 ? '#10b981' : '#f43f5e';
      notionalOrPnlHtml = `<span style="font-weight:800; font-family:var(--font-mono); font-size:12px; color:${rCol};">${rVal >= 0 ? '+' : ''}${rVal.toFixed(2)}R</span>`;
      if (t.gross_r !== undefined && t.gross_r !== null && t.gross_r !== t.r_net) {
        notionalOrPnlHtml += `<div style="font-size:9px; color:var(--text-muted);">Gross: ${Number(t.gross_r).toFixed(2)}R</div>`;
      }
    } else if (t.pnl_dollars !== undefined && t.pnl_dollars !== null) {
      const dVal = Number(t.pnl_dollars);
      notionalOrPnlHtml = `<div style="font-weight:700; font-family:var(--font-mono); font-size:12px; color:var(--text-main);">$${Math.abs(dVal).toLocaleString('en-US', {minimumFractionDigits:2, maximumFractionDigits:2})}</div><div style="font-size:9px; color:var(--text-muted);">${t.exit_price ? 'Realized P&amp;L' : 'Notional'}</div>`;
    }

    let fillQtyHtml = '--';
    if (t.fill_price !== undefined && t.fill_price !== null) {
      const qtyStr = t.quantity ? `${t.quantity} ${isOption ? 'ctc' : 'shs'} @ ` : '';
      fillQtyHtml = `
        <div style="font-weight:800; color:var(--text-main); font-family:var(--font-mono); font-size:12px;">${qtyStr}$${Number(t.fill_price).toFixed(2)}</div>
        <div style="font-size:10px; color:var(--text-muted); font-family:var(--font-mono);">${esc(t.fill_date || t.date || '')}</div>
      `;
    }

    const exitHtml = (t.exit_price !== undefined && t.exit_price !== null)
      ? `<div style="font-weight:800; color:var(--text-main); font-family:var(--font-mono); font-size:12px;">$${Number(t.exit_price).toFixed(2)}</div><div style="font-size:10px; color:var(--text-muted); font-family:var(--font-mono);">${esc(t.exit_date || '')}</div>`
      : '<span style="color:var(--text-muted);">Filled / Settled</span>';

    return `
      <tr style="border-bottom:1px solid var(--border);">
        <td style="padding:10px 12px;">
          <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
            <span style="color:var(--text-bright, #fff); font-size:12px; font-weight:800;">${esc(t.name)}</span>
            <span class="pill" style="font-size:8.5px; padding:1px 5px; color:var(--text-muted);">${esc(t.source)}</span>
            ${t.account ? `<span class="pill" style="font-size:8.5px; padding:1px 5px; color:var(--cyan); font-family:var(--font-mono);">${esc(t.account)}</span>` : ''}
          </div>
          <div style="font-size:10.5px; color:var(--text-muted); margin-top:3px; display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
            <span>📅 ${esc(t.fill_date || t.date || '')}</span>
            ${t.order_type ? `<span>· Order: <strong>${esc(t.order_type)}</strong></span>` : ''}
            ${t.entry_type ? `<span>· Setup: <strong>${esc(t.entry_type)}</strong></span>` : ''}
          </div>
        </td>
        <td style="text-align:center; padding:10px 6px;">${assetBadge}</td>
        <td style="text-align:center; padding:10px 6px;">${sideBadge}</td>
        <td style="text-align:center; padding:10px 6px;">${stBadge}</td>
        <td style="padding:10px 8px;">${fillQtyHtml}</td>
        <td style="padding:10px 8px;">${exitHtml}</td>
        <td style="text-align:right; padding:10px 10px;">${notionalOrPnlHtml}</td>
        <td style="font-size:11px; color:var(--text-muted); padding:10px 10px; max-width:240px;">
          <div style="color:var(--text-main); font-weight:600; overflow:hidden; text-overflow:ellipsis;">${esc(t.notes || t.exit_reason || '--')}</div>
          ${t.bars_held ? `<div style="font-size:9.5px; color:var(--text-muted); margin-top:2px;">Held: ${t.bars_held} bars</div>` : ''}
        </td>
      </tr>
    `;
  },

  setModalTradesFilter(filterName) {
    this._tradesModalFilter = filterName;
    const ticker = (window.AppState.currentReportData && window.AppState.currentReportData.ticker) || '';
    const data = this._tradesModalCache[ticker];
    if (!data) return;

    ['all', 'schwab', 'options', 'equity', 'ai'].forEach(f => {
      const btn = document.getElementById(`modal-filter-trades-${f}-btn`);
      if (btn) {
        const isActive = (f === filterName);
        btn.style.background = isActive ? 'var(--cyan)' : 'transparent';
        btn.style.color = isActive ? '#000' : 'var(--text-muted)';
      }
    });

    const filtered = this._filterModalTrades(data.trades || [], filterName);
    const tbody = document.getElementById('modal-trades-table-body');
    const countPill = document.getElementById('modal-trades-filtered-count');
    if (countPill) countPill.innerText = `${filtered.length} Fills`;

    if (tbody) {
      if (filtered.length === 0) {
        tbody.innerHTML = `
          <tr>
            <td colspan="8" style="padding:30px; text-align:center; color:var(--text-muted);">
              <div style="font-size:13px; font-weight:700;">No filled &amp; closed trades found for filter: "${filterName.toUpperCase()}"</div>
              <button class="btn secondary" onclick="AppSwing.setModalTradesFilter('all')" style="margin-top:8px; font-size:11px; padding:4px 10px; cursor:pointer;">View All Fills</button>
            </td>
          </tr>
        `;
      } else {
        tbody.innerHTML = filtered.map(t => this._buildModalTradeRow(t)).join('');
      }
    }
  },

  async renderTradesTab(ticker, forceRefresh = false) {
    const el = document.getElementById('modal-body');
    if (!el) return;
    const esc = (s) => (s === null || s === undefined) ? '' : String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    el.innerHTML = `<div style="padding:40px; text-align:center; color:var(--text-muted);">⏳ Loading filled &amp; closed trades for <strong>$${esc(ticker)}</strong>...</div>`;
    try {
      const url = `/api/research/${encodeURIComponent(ticker)}/trades${forceRefresh ? '?refresh=true' : ''}`;
      const res = await fetch(url);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      this._tradesModalCache[ticker] = data;
      const trades = data.trades || [];
      const summary = data.summary || {};

      const countEl = document.getElementById('modal-trades-count');
      if (countEl) countEl.innerText = trades.length;

      const schwabRecords = this._filterModalTrades(trades, 'schwab');
      const optionsRecords = this._filterModalTrades(trades, 'options');
      const equityRecords = this._filterModalTrades(trades, 'equity');
      const aiRecords = this._filterModalTrades(trades, 'ai');

      if (trades.length === 0) {
        el.innerHTML = `
          <div style="padding:50px 20px; text-align:center; color:var(--text-muted);">
            <div style="font-size:32px; margin-bottom:12px;">💼</div>
            <div style="font-size:15px; font-weight:800; color:var(--text-main); margin-bottom:6px;">No Filled &amp; Closed Trades for $${esc(ticker)}</div>
            <div style="font-size:12px; max-width:440px; margin:0 auto 16px; line-height:1.5;">No filled Schwab broker executions or completed research trades found for $${esc(ticker)}.</div>
            <div style="display:flex; justify-content:center; gap:10px;">
              <button class="btn" style="background:var(--cyan); color:#000; font-weight:700; font-size:12px; padding:6px 14px; cursor:pointer;" onclick="AppSwing.renderTradesTab('${esc(ticker)}', true)">🔄 Sync Schwab Orders</button>
              <button class="btn secondary" style="font-size:12px; padding:6px 14px; cursor:pointer;" onclick="AppSwing.switchDossierTab('plan')">🎯 View Trade Plan</button>
            </div>
          </div>
        `;
        return;
      }

      const activeFilter = this._tradesModalFilter || 'all';
      const displayTrades = this._filterModalTrades(trades, activeFilter);
      const tableRows = displayTrades.map(t => this._buildModalTradeRow(t)).join('');

      el.innerHTML = `
        <div style="display:flex; flex-direction:column; gap:14px; padding:12px 14px;">
          <!-- Performance & Broker Scorecard -->
          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(130px, 1fr)); gap:10px;">
            <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:10px 14px;">
              <div style="font-size:10px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">Filled &amp; Closed Fills</div>
              <div style="font-size:18px; font-weight:900; color:var(--cyan); font-family:var(--font-mono);">${trades.length}</div>
              <div style="font-size:9.5px; color:var(--text-muted);">Completed Trades</div>
            </div>
            <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:10px 14px;">
              <div style="font-size:10px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">Schwab Executions</div>
              <div style="font-size:18px; font-weight:900; color:var(--emerald); font-family:var(--font-mono);">${schwabRecords.length}</div>
              <div style="font-size:9.5px; color:var(--text-muted);">Linked Accounts</div>
            </div>
            <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:10px 14px;">
              <div style="font-size:10px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">Options Fills</div>
              <div style="font-size:18px; font-weight:900; color:#a78bfa; font-family:var(--font-mono);">${optionsRecords.length}</div>
              <div style="font-size:9.5px; color:var(--text-muted);">Spreads &amp; Calls/Puts</div>
            </div>
            <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:10px 14px;">
              <div style="font-size:10px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">Equity Fills</div>
              <div style="font-size:18px; font-weight:900; color:var(--text-bright, #fff); font-family:var(--font-mono);">${equityRecords.length}</div>
              <div style="font-size:9.5px; color:var(--text-muted);">Shares Executed</div>
            </div>
            <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:10px 14px;">
              <div style="font-size:10px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">Suggestion Win Rate</div>
              <div style="font-size:18px; font-weight:900; color:${(summary.win_rate_pct || 0) >= 50 ? 'var(--emerald)' : 'var(--amber)'}; font-family:var(--font-mono);">${summary.win_rate_pct || 0}%</div>
              <div style="font-size:9.5px; color:var(--text-muted);">${summary.wins || 0}W / ${summary.losses || 0}L (${summary.closed_trades || 0} closed)</div>
            </div>
          </div>

          <!-- Ledger Table with Filter Bar -->
          <div style="background:var(--bg-surface); border:1px solid var(--border); border-radius:8px; overflow:hidden;">
            <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px; padding:10px 14px; background:var(--bg-subtle); border-bottom:1px solid var(--border);">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:13px; font-weight:800; color:var(--cyan); font-family:var(--font-heading);">💼 Filled &amp; Closed Trades for $${esc(ticker)}</span>
                <span class="pill" id="modal-trades-filtered-count" style="font-size:10px; font-weight:700;">${displayTrades.length} Fills</span>
              </div>
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                <!-- Filter Buttons -->
                <div style="display:inline-flex; background:var(--bg-surface); border:1px solid var(--border); border-radius:6px; padding:2px; gap:2px;">
                  <button id="modal-filter-trades-all-btn" onclick="AppSwing.setModalTradesFilter('all')" style="font-size:11px; padding:3px 9px; border-radius:4px; font-weight:700; cursor:pointer; border:none; transition:all 0.15s ease; background:${activeFilter === 'all' ? 'var(--cyan)' : 'transparent'}; color:${activeFilter === 'all' ? '#000' : 'var(--text-muted)'};">All (${trades.length})</button>
                  <button id="modal-filter-trades-schwab-btn" onclick="AppSwing.setModalTradesFilter('schwab')" style="font-size:11px; padding:3px 9px; border-radius:4px; font-weight:700; cursor:pointer; border:none; transition:all 0.15s ease; background:${activeFilter === 'schwab' ? 'var(--cyan)' : 'transparent'}; color:${activeFilter === 'schwab' ? '#000' : 'var(--text-muted)'};">Schwab Fills (${schwabRecords.length})</button>
                  <button id="modal-filter-trades-options-btn" onclick="AppSwing.setModalTradesFilter('options')" style="font-size:11px; padding:3px 9px; border-radius:4px; font-weight:700; cursor:pointer; border:none; transition:all 0.15s ease; background:${activeFilter === 'options' ? 'var(--cyan)' : 'transparent'}; color:${activeFilter === 'options' ? '#000' : 'var(--text-muted)'};">Options (${optionsRecords.length})</button>
                  <button id="modal-filter-trades-equity-btn" onclick="AppSwing.setModalTradesFilter('equity')" style="font-size:11px; padding:3px 9px; border-radius:4px; font-weight:700; cursor:pointer; border:none; transition:all 0.15s ease; background:${activeFilter === 'equity' ? 'var(--cyan)' : 'transparent'}; color:${activeFilter === 'equity' ? '#000' : 'var(--text-muted)'};">Equity (${equityRecords.length})</button>
                  ${aiRecords.length > 0 ? `<button id="modal-filter-trades-ai-btn" onclick="AppSwing.setModalTradesFilter('ai')" style="font-size:11px; padding:3px 9px; border-radius:4px; font-weight:700; cursor:pointer; border:none; transition:all 0.15s ease; background:${activeFilter === 'ai' ? 'var(--cyan)' : 'transparent'}; color:${activeFilter === 'ai' ? '#000' : 'var(--text-muted)'};">AI Closed (${aiRecords.length})</button>` : ''}
                </div>
                <button class="btn secondary" onclick="AppSwing.renderTradesTab('${esc(ticker)}', true)" style="font-size:11px; padding:3px 10px; cursor:pointer;" title="Sync fresh fills from Schwab API">🔄 Refresh Fills</button>
              </div>
            </div>

            <div style="overflow-x:auto;">
              <table class="data-table" style="width:100%; border-collapse:collapse; font-size:12px;">
                <thead>
                  <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border); font-size:10px; text-transform:uppercase; color:var(--text-muted);">
                    <th style="text-align:left; padding:8px 12px;">Order / Setup &amp; Details</th>
                    <th style="text-align:center; padding:8px 6px;">Asset</th>
                    <th style="text-align:center; padding:8px 6px;">Instruction</th>
                    <th style="text-align:center; padding:8px 6px;">Status</th>
                    <th style="text-align:left; padding:8px 8px;">Fill Price &amp; Time</th>
                    <th style="text-align:left; padding:8px 8px;">Exit</th>
                    <th style="text-align:right; padding:8px 10px;">Notional / P&amp;L</th>
                    <th style="text-align:left; padding:8px 10px;">Notes &amp; Execution Details</th>
                  </tr>
                </thead>
                <tbody id="modal-trades-table-body">
                  ${tableRows}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      `;
    } catch (e) {
      el.innerHTML = `
        <div style="padding:40px; text-align:center; color:var(--text-muted);">
          <div style="font-size:28px; margin-bottom:10px;">⚠️</div>
          <div style="font-size:14px; font-weight:700; color:var(--text-main); margin-bottom:6px;">Failed to Load Trade History</div>
          <div style="font-size:11px; margin-bottom:14px;">${esc(e.message)}</div>
          <button class="btn" style="background:var(--cyan); color:#000; font-weight:700; font-size:11px; padding:4px 12px; cursor:pointer;" onclick="AppSwing.renderTradesTab('${esc(ticker)}', true)">Retry Sync</button>
        </div>
      `;
    }
  },

  switchReportDate(newDate) {
    const data = window.AppState.currentReportData;
    const ticker = data ? data.ticker : 'AAPL';
    if (newDate) {
      this.openReportModal(newDate, ticker);
    }
  },

  minimizeReportModal(event) {
    if (event) event.stopPropagation();
    const modal = document.getElementById('report-modal');
    const modalContent = modal ? modal.querySelector('.modal-content') : null;
    if (!modal || !modalContent) return;

    modal.classList.add('minimized');
    modal.classList.remove('collapsed');

    // Explicit inline floating chat window styles
    modal.style.background = 'transparent';
    modal.style.pointerEvents = 'none';
    modal.style.backdropFilter = 'none';
    modal.style.padding = '0';
    modal.style.display = 'flex';
    modal.style.alignItems = 'flex-end';
    modal.style.justifyContent = 'flex-end';
    modal.style.zIndex = '999999';

    modalContent.style.position = 'fixed';
    modalContent.style.bottom = '20px';
    modalContent.style.right = '24px';
    modalContent.style.width = '480px';
    modalContent.style.height = '600px';
    modalContent.style.maxHeight = 'calc(100vh - 40px)';
    modalContent.style.maxWidth = 'calc(100vw - 32px)';
    modalContent.style.pointerEvents = 'auto';
    modalContent.style.boxShadow = '0 16px 50px rgba(0, 0, 0, 0.55), 0 0 0 1px var(--border)';
    modalContent.style.border = 'none';
    modalContent.style.borderRadius = '12px';

    const splitCont = document.getElementById('modal-split-container');
    const reportPane = document.getElementById('modal-report-pane');
    const posPane = document.getElementById('modal-positions-pane');
    const resizer = document.getElementById('modal-chat-resizer');
    const copilotDrawer = document.getElementById('modal-copilot-drawer');
    if (splitCont) splitCont.style.display = 'flex';
    if (reportPane) reportPane.style.display = 'none';
    if (posPane) posPane.style.display = 'none';
    if (resizer) resizer.style.display = 'none';
    if (copilotDrawer) {
      copilotDrawer.style.width = '100%';
      copilotDrawer.style.maxWidth = '100%';
      copilotDrawer.style.flex = '1';
      copilotDrawer.style.display = 'flex';
    }

    const activeTicker = window.AppState.activeChatTicker || (window.AppState.currentReportData ? window.AppState.currentReportData.ticker : 'CHAT');
    const titleEl = document.getElementById('modal-ticker-title');
    if (titleEl) titleEl.innerText = `💬 ${activeTicker} Copilot`;
    const pulse = document.getElementById('modal-minimized-pulse');
    if (pulse) pulse.style.display = 'inline-block';

    const expandBtn = document.getElementById('btn-modal-expand-full');
    if (expandBtn) {
      expandBtn.style.display = 'inline-flex';
      expandBtn.innerHTML = '<span style="font-size:11px;">🗖</span> Maximize';
      expandBtn.className = 'modal-action-btn primary';
      expandBtn.title = 'Maximize to full dossier modal';
    }

    const minBtn = document.getElementById('btn-modal-min-toggle');
    if (minBtn) {
      minBtn.innerHTML = '<span style="font-size:12px;">➖</span> Collapse';
      minBtn.title = 'Collapse chat to bottom dock pill';
    }

    const togglePosBtn = document.getElementById('btn-toggle-positions-pane');
    if (togglePosBtn) togglePosBtn.style.display = 'none';

    this.renderActiveChatTabs();
    this.initModalHeaderDrag();
  },

  initModalHeaderDrag() {
    const header = document.getElementById('modal-header');
    const modal = document.getElementById('report-modal');
    if (!header || !modal || header._hasDragAttached) return;
    header._hasDragAttached = true;

    let isDragging = false;
    let startX = 0, startY = 0, startLeft = 0, startTop = 0;
    const modalContent = modal.querySelector('.modal-content');

    header.addEventListener('mousedown', (e) => {
      if (e.button !== 0) return;
      if (!modal.classList.contains('minimized')) return;
      if (e.target.closest('button') || e.target.closest('input') || e.target.closest('select') || e.target.closest('a')) return;

      e.preventDefault();
      isDragging = true;
      document.body.classList.add('chat-resizing');

      const rect = modalContent.getBoundingClientRect();
      startX = e.clientX;
      startY = e.clientY;
      startLeft = rect.left;
      startTop = rect.top;

      modalContent.style.left = `${startLeft}px`;
      modalContent.style.top = `${startTop}px`;
      modalContent.style.right = 'auto';
      modalContent.style.bottom = 'auto';
    });

    window.addEventListener('mousemove', (e) => {
      if (!isDragging || !modalContent) return;
      const dx = e.clientX - startX;
      const dy = e.clientY - startY;

      let newLeft = startLeft + dx;
      let newTop = startTop + dy;

      const maxLeft = Math.max(10, window.innerWidth - modalContent.offsetWidth - 10);
      const maxTop = Math.max(10, window.innerHeight - modalContent.offsetHeight - 10);

      newLeft = Math.max(10, Math.min(newLeft, maxLeft));
      newTop = Math.max(10, Math.min(newTop, maxTop));

      modalContent.style.left = `${newLeft}px`;
      modalContent.style.top = `${newTop}px`;
    });

    window.addEventListener('mouseup', () => {
      if (!isDragging) return;
      isDragging = false;
      document.body.classList.remove('chat-resizing');
    });
  },

  dismissMinimizedDock(event) {
    if (event) event.stopPropagation();
    const dock = document.getElementById('minimized-dossier-dock');
    if (dock) dock.style.display = 'none';
  },

  restoreReportModal(event) {
    if (event) event.stopPropagation();
    const dock = document.getElementById('minimized-dossier-dock');
    if (dock) dock.style.display = 'none';

    const modal = document.getElementById('report-modal');
    const modalContent = modal ? modal.querySelector('.modal-content') : null;
    if (!modal || !modalContent) return;

    modal.classList.remove('minimized');
    modal.classList.remove('collapsed');

    // Reset inline styles to return to full-screen 2-column modal
    modal.style.background = '';
    modal.style.pointerEvents = '';
    modal.style.backdropFilter = '';
    modal.style.padding = '';
    modal.style.display = 'flex';
    modal.style.alignItems = '';
    modal.style.justifyContent = '';
    modal.style.zIndex = '';

    modalContent.style.position = '';
    modalContent.style.bottom = '';
    modalContent.style.right = '';
    modalContent.style.left = '';
    modalContent.style.top = '';
    modalContent.style.width = '96vw';
    modalContent.style.maxWidth = '1480px';
    modalContent.style.height = '92vh';
    modalContent.style.maxHeight = '';
    modalContent.style.minWidth = '';
    modalContent.style.pointerEvents = '';
    modalContent.style.boxShadow = '';
    modalContent.style.border = '';
    modalContent.style.borderRadius = '';

    const splitCont = document.getElementById('modal-split-container');
    const reportPane = document.getElementById('modal-report-pane');
    const posPane = document.getElementById('modal-positions-pane');
    const resizer = document.getElementById('modal-chat-resizer');
    const copilotDrawer = document.getElementById('modal-copilot-drawer');
    if (splitCont) splitCont.style.display = 'flex';
    if (reportPane) reportPane.style.display = 'flex';
    if (posPane) posPane.style.display = (window.AppState.showPositionsPane !== false) ? 'flex' : 'none';
    if (resizer) resizer.style.display = 'flex';
    if (copilotDrawer && window.AppChat) {
      const savedW = parseFloat(localStorage.getItem('modal_copilot_w')) || 420;
      window.AppChat.applyModalChatWidth(savedW);
    }

    const data = window.AppState.currentReportData;
    const ticker = data ? data.ticker : (window.AppState.activeChatTicker || 'REPORT');
    const date = data ? data.date : '';

    const titleEl = document.getElementById('modal-ticker-title');
    if (titleEl) titleEl.innerText = `${ticker} RESEARCH REPORT (${date || 'Active'})`;
    const pulse = document.getElementById('modal-minimized-pulse');
    if (pulse) pulse.style.display = 'none';

    const expandBtn = document.getElementById('btn-modal-expand-full');
    if (expandBtn) expandBtn.style.display = 'none';

    const minBtn = document.getElementById('btn-modal-min-toggle');
    if (minBtn) {
      minBtn.innerHTML = '<span style="font-size:12px;">🗕</span> Float Chat';
      minBtn.title = 'Float as bottom-right chat window';
    }

    const togglePosBtn = document.getElementById('btn-toggle-positions-pane');
    if (togglePosBtn) togglePosBtn.style.display = 'inline-flex';

    this.renderActiveChatTabs();
    if (window.AppChat) {
      window.AppChat.initModalChatResize();
    }
  },

  toggleMinimizeReportModal(event) {
    if (event) event.stopPropagation();
    const modal = document.getElementById('report-modal');
    const modalContent = modal ? modal.querySelector('.modal-content') : null;
    if (!modal || !modalContent) return;

    if (modal.classList.contains('minimized')) {
      if (modal.classList.contains('collapsed')) {
        // Expand back to floating chat
        modal.classList.remove('collapsed');
        modalContent.style.height = '600px';
        modalContent.style.width = '480px';
        modalContent.style.borderRadius = '12px';
        const splitCont = document.getElementById('modal-split-container');
        if (splitCont) splitCont.style.display = 'flex';
        const copilotDrawer = document.getElementById('modal-copilot-drawer');
        if (copilotDrawer) copilotDrawer.style.display = 'flex';
        const minBtn = document.getElementById('btn-modal-min-toggle');
        if (minBtn) {
          minBtn.innerHTML = '<span style="font-size:12px;">➖</span> Collapse';
          minBtn.title = 'Collapse chat to bottom dock pill';
        }
        const expandBtn = document.getElementById('btn-modal-expand-full');
        if (expandBtn) {
          expandBtn.style.display = 'inline-flex';
          expandBtn.innerHTML = '<span style="font-size:11px;">🗖</span> Maximize';
          expandBtn.className = 'modal-action-btn primary';
          expandBtn.title = 'Maximize to full dossier modal';
        }
      } else {
        // Collapse to dock pill
        modal.classList.add('collapsed');
        modalContent.style.height = '52px';
        modalContent.style.width = 'auto';
        modalContent.style.minWidth = '440px';
        modalContent.style.maxWidth = '760px';
        modalContent.style.borderRadius = '26px';
        const splitCont = document.getElementById('modal-split-container');
        if (splitCont) splitCont.style.display = 'none';
        const minBtn = document.getElementById('btn-modal-min-toggle');
        if (minBtn) {
          minBtn.innerHTML = '<span style="font-size:12px;">💬</span> Open Chat';
          minBtn.title = 'Expand to floating chat window';
        }
        const expandBtn = document.getElementById('btn-modal-expand-full');
        if (expandBtn) {
          expandBtn.style.display = 'inline-flex';
          expandBtn.innerHTML = '<span style="font-size:11px;">🗖</span> Maximize';
          expandBtn.className = 'modal-action-btn primary';
          expandBtn.title = 'Maximize to full dossier modal';
        }
      }
      this.renderActiveChatTabs();
    } else {
      this.minimizeReportModal(event);
    }
  },

  closeReportModal(event) {
    if (event) event.stopPropagation();
    const modal = document.getElementById('report-modal');
    const modalContent = modal ? modal.querySelector('.modal-content') : null;
    if (modal) {
      if (this._modalLivePricePollTimer) {
        clearInterval(this._modalLivePricePollTimer);
        this._modalLivePricePollTimer = null;
      }
      modal.classList.remove('minimized');
      modal.classList.remove('collapsed');
      modal.style.display = 'none';
      if (modalContent) {
        modalContent.style.position = '';
        modalContent.style.bottom = '';
        modalContent.style.right = '';
        modalContent.style.left = '';
        modalContent.style.top = '';
        modalContent.style.width = '96vw';
        modalContent.style.maxWidth = '1480px';
        modalContent.style.height = '92vh';
      }
      window.AppState.activeChats = [];
      window.AppState.activeChatTicker = '';
      this.renderActiveChatTabs();
    }
    const dock = document.getElementById('minimized-dossier-dock');
    if (dock) dock.style.display = 'none';
  },

  async triggerDeepResearch(ticker, date) {
    ticker = (ticker || '').toUpperCase().trim();
    if (!ticker) return;
    try {
      const res = await fetch('/api/research/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ticker: ticker, mode: 'full', date: date, force: true })
      });
      if (window.AppStatus) {
        window.AppStatus.updateStatus();
        window.AppStatus.loadJobs();
      }
      if (window.AppUtils && window.AppUtils.showToast) {
        window.AppUtils.showToast(`🔬 Dispatched deep research for ${ticker}`, 'success');
      } else {
        alert(`Dispatched deep research for ${ticker}`);
      }
    } catch (e) {
      alert(`Failed to trigger deep research: ${e.message}`);
    }
  },

  async rerunDeepResearchFromModal(event) {
    if (event) event.stopPropagation();
    const ticker = (window.AppState ? window.AppState.activeChatTicker : '') || '';
    if (!ticker) return;
    this.closeReportModal();
    if (window.App && typeof window.App.switchDesk === 'function') {
      window.App.switchDesk('swing');
    }
    this.setTicker(ticker);
    await this.launchResearch(null, true);
  },

  _modalSubTabs: {
    arb: 'directive',
    plan: 'calc',
    chart: 'tv',
    flow: 'options',
  },

  switchDossierSubTab(primaryTab, subTab) {
    if (!this._modalSubTabs) this._modalSubTabs = {};
    this._modalSubTabs[primaryTab] = subTab;
    this.switchDossierTab(primaryTab, subTab);
  },

  switchDossierTab(tab, subTab = null) {
    // Aliases for backwards compatibility
    const tabAliases = {
      'local': 'dec',
      'tv': 'chart',
      'sum': 'arb',
      'ind': 'arb',
      'debate': 'arb',
      'dp': 'flow',
      'pnl': 'flow',
    };
    if (tab === 'tv') subTab = 'tv';
    if (tab === 'sum') subTab = 'model_a';
    if (tab === 'ind') subTab = 'model_b';
    if (tab === 'debate') subTab = 'debate';
    if (tab === 'dp') subTab = 'darkpool';
    if (tab === 'pnl') subTab = 'pnl';
    if (tabAliases[tab]) tab = tabAliases[tab];

    if (!this._modalSubTabs) this._modalSubTabs = {};
    if (subTab) {
      this._modalSubTabs[tab] = subTab;
    }

    window.AppState.activeDossierTab = tab;
    if (window.AppState.activeChats && window.AppState.activeChatTicker) {
      const activeChat = window.AppState.activeChats.find(c => c.ticker === window.AppState.activeChatTicker);
      if (activeChat) activeChat.activeTab = tab;
    }

    ['dec', 'arb', 'plan', 'chart', 'flow', 'trades', 'history'].forEach(t => {
      const btn = document.getElementById(`tab-${t}-btn`);
      if (btn) btn.className = `tab-btn ${t === tab ? 'active' : ''}`;
    });

    const bodyEl = document.getElementById('modal-body');
    const data = window.AppState.currentReportData;
    if (!bodyEl || !data) return;

    const currentSub = this._modalSubTabs[tab];

    if (tab === 'dec') {
      const localContent = data.local_dossier_md || data.arbitration_md || data.summary_md || '';
      const spotStr = (data.live_price || data.spot_price) ? `$${Number(data.live_price || data.spot_price).toFixed(2)}` : '--';
      const verdict = (data.verdict || data.decision || 'RESEARCH').toUpperCase();
      const styleReason = data.style_reason || (data.style && data.style.reason) || '';

      const heroHtml = `
        <div style="background:linear-gradient(135deg, rgba(6,182,212,0.1), rgba(59,130,246,0.06)); border:1px solid rgba(6,182,212,0.28); border-radius:8px; padding:12px 16px; margin-bottom:14px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
          <div>
            <div style="display:flex; align-items:center; gap:8px;">
              <span style="font-weight:800; color:var(--text-main); font-size:14px; font-family:'Outfit',sans-serif;">🧭 $${data.ticker} · Decision Hero</span>
              <span class="badge in_zone" style="font-size:10.5px; padding:2px 8px; font-weight:800;">${verdict}</span>
              <span class="pill cyan" style="font-size:10px; padding:1px 6px;">Spot ${spotStr}</span>
              <span class="pill blue" style="font-size:10px; padding:1px 6px;">${data.date || 'Today'}</span>
            </div>
            ${styleReason ? `<div style="font-size:11.5px; color:var(--text-muted); margin-top:4px;"><em>Style:</em> ${styleReason}</div>` : ''}
          </div>
          <div style="display:flex; gap:6px; flex-wrap:wrap;">
            <button class="btn" style="background:var(--cyan); color:#000; font-weight:700; font-size:11px; padding:4px 10px; cursor:pointer;" onclick="AppSwing.triggerDeepResearch('${data.ticker}', '${data.date}')">
              🔬 Run Deep Research
            </button>
            <button class="btn secondary" style="font-size:11px; padding:4px 10px; cursor:pointer;" onclick="AppSwing.switchDossierTab('chart', 'tv')">
              📈 Live Chart
            </button>
            <button class="btn secondary" style="font-size:11px; padding:4px 10px; cursor:pointer;" onclick="AppSwing.switchDossierTab('plan')">
              🎯 Trade Plan
            </button>
            <button class="btn secondary" style="font-size:11px; padding:4px 10px; cursor:pointer;" onclick="AppChat.startFreshModalSession()">
              🔄 Fresh Copilot
            </button>
          </div>
        </div>
      `;

      if (localContent) {
        bodyEl.innerHTML = heroHtml + window.AppUtils.renderMarkdown(localContent);
      } else {
        bodyEl.innerHTML = heroHtml + `
          <div style="padding:40px; text-align:center; color:var(--text-muted);">
            <h3>No Decision Dossier Available</h3>
            <p>No triage dossier recorded for <strong>${data.ticker}</strong> on ${data.date || 'this date'}.</p>
            <button class="btn" style="background:var(--cyan); color:#000; font-weight:700; font-size:12px; padding:6px 14px; margin-top:10px; cursor:pointer;" onclick="AppSwing.triggerDeepResearch('${data.ticker}', '${data.date}')">
              🔬 Run Research Now
            </button>
          </div>
        `;
      }

    } else if (tab === 'arb') {
      const sub = currentSub || 'directive';
      const arbContent = data.arbitration_md || '';
      const sumContent = data.summary_md || '';
      const indContent = data.independent_md || '';
      const debateMd = data.debate_md || '';
      const debateContent = data.debate_json || '';

      const subNavHtml = `
        <div class="subtab-nav-strip" style="display:flex; align-items:center; gap:6px; margin-bottom:14px; border-bottom:1px solid var(--border); padding-bottom:8px;">
          <button class="btn secondary ${sub === 'directive' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('arb', 'directive')" style="font-size:11px; font-weight:700;">⚖️ PM Directive</button>
          <button class="btn secondary ${sub === 'model_a' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('arb', 'model_a')" style="font-size:11px; font-weight:700;">📊 Model A (Dual-Pass)</button>
          <button class="btn secondary ${sub === 'model_b' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('arb', 'model_b')" style="font-size:11px; font-weight:700;">🧭 Model B (Independent)</button>
          <button class="btn secondary ${sub === 'debate' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('arb', 'debate')" style="font-size:11px; font-weight:700;">🐂/🐻 Debate &amp; Rebuttals</button>
        </div>
      `;

      let inner = '';
      if (sub === 'directive') {
        inner = arbContent ? window.AppUtils.renderMarkdown(arbContent) : '<div style="padding:40px; text-align:center; color:var(--text-muted);"><h3>PM Arbitration Pending</h3><p>Run Deep Research to trigger Quantitative PM Arbitration.</p></div>';
      } else if (sub === 'model_a') {
        inner = sumContent ? window.AppUtils.renderMarkdown(sumContent) : '<div style="padding:40px; text-align:center; color:var(--text-muted);"><h3>Model A Synthesis Pending</h3></div>';
      } else if (sub === 'model_b') {
        inner = indContent ? window.AppUtils.renderMarkdown(indContent) : '<div style="padding:40px; text-align:center; color:var(--text-muted);"><h3>Model B Independent Research Pending</h3></div>';
      } else if (sub === 'debate') {
        inner = debateMd
          ? window.AppUtils.renderMarkdown(debateMd)
          : (debateContent ? `<pre style="background:var(--bg-subtle); padding:16px; border-radius:6px; overflow-x:auto; font-size:11.5px; font-family:'JetBrains Mono',monospace;">${typeof debateContent === 'object' ? JSON.stringify(debateContent, null, 2) : window.AppUtils.escapeHtml(debateContent)}</pre>` : '<div style="padding:40px; text-align:center; color:var(--text-muted);"><h3>Debate Transcript Pending</h3></div>');
      }

      bodyEl.innerHTML = subNavHtml + inner;

    } else if (tab === 'plan') {
      this.togglePositionsPane(false);
      let graphHtml = '';
      if (window.TradeLevelGraph && typeof window.TradeLevelGraph.renderLevelGraphHtml === 'function') {
        graphHtml = window.TradeLevelGraph.renderLevelGraphHtml(data);
      }
      if (!graphHtml) {
        bodyEl.innerHTML = `
          <div style="padding:40px; text-align:center; color:var(--text-muted);">
            <div style="font-size:24px; margin-bottom:10px;">🎯</div>
            <h3 style="color:var(--text-main); margin-bottom:8px;">Trade Plan Pending</h3>
            <p style="font-size:12px;">Structured entry, stop, and target levels have not been generated yet for <strong>${data.ticker}</strong>.</p>
            <button class="btn" style="background:var(--cyan); color:#000; font-weight:700; font-size:12px; padding:6px 14px; margin-top:10px; cursor:pointer;" onclick="AppSwing.triggerDeepResearch('${data.ticker}', '${data.date}')">
              🔬 Run Deep Research
            </button>
          </div>
        `;
      } else {
        bodyEl.innerHTML = `
          <div style="padding:12px 16px; max-width:1100px; margin:0 auto;">
            ${graphHtml}
          </div>
        `;
        if (window.TradeLevelGraph && typeof window.TradeLevelGraph.attachHandlers === 'function') {
          window.TradeLevelGraph.attachHandlers(bodyEl);
        }
      }

    } else if (tab === 'chart') {
      const sub = currentSub || 'tv';
      const zoomUrl = data.zoom_chart_url;
      const plainUrl = data.plain_chart_url;
      const sym = (data.ticker || 'STOCK').toUpperCase();

      const subNavHtml = `
        <div class="subtab-nav-strip" style="display:flex; align-items:center; gap:6px; margin-bottom:14px; border-bottom:1px solid var(--border); padding-bottom:8px;">
          <button class="btn secondary ${sub === 'tv' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('chart', 'tv')" style="font-size:11px; font-weight:700;">⚡ Live Interactive Chart</button>
          <button class="btn secondary ${sub === 'zoom' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('chart', 'zoom')" style="font-size:11px; font-weight:700;">🔍 90-Day Zoom Tactical</button>
          <button class="btn secondary ${sub === 'naked' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('chart', 'naked')" style="font-size:11px; font-weight:700;">📊 Daily Naked Structure</button>
        </div>
      `;

      let inner = '';
      if (sub === 'tv') {
        inner = `
          <div id="modal-tv-chart-wrap" style="height:100%; min-height:580px; display:flex; flex-direction:column; border:1px solid var(--border); border-radius:8px; overflow:hidden;"></div>
        `;
      } else if (sub === 'zoom') {
        inner = zoomUrl ? `
          <div style="background:var(--bg-subtle); padding:12px; border-radius:8px; border:1px solid var(--border);">
            <div style="font-size:12px; font-weight:700; color:var(--text-main); margin-bottom:8px;">🔍 90-Day Zoom Tactical Chart (with Indicators &amp; Volume Profile Nodes)</div>
            <img src="${zoomUrl}" class="chart-img" alt="${sym} Zoom Chart" style="max-width:100%; border-radius:6px; cursor:pointer;" onclick="window.open('${zoomUrl}', '_blank')"/>
          </div>
        ` : '<div style="padding:40px; text-align:center; color:var(--text-muted);"><h3>No 90-Day Zoom Chart</h3><p>Screenshots are captured during deep research scrape passes.</p></div>';
      } else if (sub === 'naked') {
        inner = plainUrl ? `
          <div style="background:var(--bg-subtle); padding:12px; border-radius:8px; border:1px solid var(--border);">
            <div style="font-size:12px; font-weight:700; color:var(--text-main); margin-bottom:8px;">📊 Naked Daily Multi-Year Macro Structure</div>
            <img src="${plainUrl}" class="chart-img" alt="${sym} Plain Chart" style="max-width:100%; border-radius:6px; cursor:pointer;" onclick="window.open('${plainUrl}', '_blank')"/>
          </div>
        ` : '<div style="padding:40px; text-align:center; color:var(--text-muted);"><h3>No Naked Daily Chart</h3><p>Screenshots are captured during deep research scrape passes.</p></div>';
      }

      bodyEl.innerHTML = subNavHtml + inner;

      if (sub === 'tv') {
        setTimeout(() => {
          const wrap = document.getElementById('modal-tv-chart-wrap');
          if (wrap && window.TradeLevelGraph && typeof window.TradeLevelGraph.renderFullInteractiveChart === 'function') {
            window.TradeLevelGraph.renderFullInteractiveChart(wrap, data);
          }
        }, 20);
      }

    } else if (tab === 'flow') {
      this.togglePositionsPane(false);
      const sub = currentSub || 'options';
      const subNavHtml = `
        <div class="subtab-nav-strip" style="display:flex; align-items:center; gap:6px; margin-bottom:14px; border-bottom:1px solid var(--border); padding-bottom:8px;">
          <button class="btn secondary ${sub === 'options' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('flow', 'options')" style="font-size:11px; font-weight:700;">🔥 Options Flow &amp; GEX</button>
          <button class="btn secondary ${sub === 'darkpool' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('flow', 'darkpool')" style="font-size:11px; font-weight:700;">🟣 Dark Pool Levels</button>
          <button class="btn secondary ${sub === 'pnl' ? 'active' : ''}" onclick="AppSwing.switchDossierSubTab('flow', 'pnl')" style="font-size:11px; font-weight:700;">📊 P&amp;L Map Visualizer</button>
        </div>
      `;

      bodyEl.innerHTML = subNavHtml + `<div id="modal-flow-content">Loading order flow...</div>`;
      const flowWrap = document.getElementById('modal-flow-content');

      if (sub === 'options') {
        this.renderOptionsFlowTab(data.ticker);
      } else if (sub === 'darkpool') {
        this.renderDarkPoolTab(data.ticker);
      } else if (sub === 'pnl') {
        let graphHtml = '';
        if (window.TradeLevelGraph && typeof window.TradeLevelGraph.renderLevelGraphHtml === 'function') {
          graphHtml = window.TradeLevelGraph.renderLevelGraphHtml(data);
        }
        if (flowWrap) {
          flowWrap.innerHTML = graphHtml || '<em>No P&amp;L map available.</em>';
          if (window.TradeLevelGraph && typeof window.TradeLevelGraph.attachHandlers === 'function') {
            window.TradeLevelGraph.attachHandlers(flowWrap);
          }
        }
      }

    } else if (tab === 'trades') {
      this.togglePositionsPane(false);
      this.renderTradesTab(data.ticker);

    } else if (tab === 'history') {
      this.togglePositionsPane(false);
      const timeline = data.historical_timeline || [];
      const curDate = data.date;

      const rows = timeline.map(item => {
        const isCurrent = (item.date === curDate);
        const spotStr = item.spot ? `$${Number(item.spot).toFixed(2)}` : '--';
        const vClass = (window.AppUtils && typeof window.AppUtils.getVerdictBadgeClass === 'function')
          ? window.AppUtils.getVerdictBadgeClass(item.verdict)
          : '';
        return `
          <tr style="${isCurrent ? 'background:rgba(6,182,212,0.12); font-weight:700;' : ''}">
            <td style="padding:8px 12px; font-family:'JetBrains Mono',monospace;">${item.date}${isCurrent ? ' <span class="pill cyan" style="font-size:9px; padding:1px 5px;">CURRENT</span>' : ''}</td>
            <td style="padding:8px 12px; font-family:'JetBrains Mono',monospace;">${spotStr}</td>
            <td style="padding:8px 12px;"><span class="badge ${vClass}">${item.verdict || 'NONE'}</span></td>
            <td style="padding:8px 12px; font-size:11px; color:var(--text-muted);">${item.note || '--'}</td>
            <td style="padding:8px 12px; text-align:right;">
              <button class="btn secondary" style="font-size:10.5px; padding:2px 8px;" onclick="AppSwing.openReportModal('${item.date}', '${data.ticker}')">Inspect ↗</button>
            </td>
          </tr>
        `;
      }).join('');

      bodyEl.innerHTML = `
        <div style="padding:16px 20px; max-width:980px; margin:0 auto;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
            <div style="font-weight:800; font-size:14px; color:var(--text-main);">📜 Historical Research Timeline &amp; Thesis Drift ($${data.ticker})</div>
            <span style="font-size:11px; color:var(--text-muted);">${timeline.length} historical passes recorded</span>
          </div>
          <table style="width:100%; border-collapse:collapse; background:var(--bg-subtle); border-radius:6px; overflow:hidden; font-size:12px;">
            <thead>
              <tr style="border-bottom:1px solid var(--border); text-align:left; color:var(--text-muted); font-size:10.5px; text-transform:uppercase;">
                <th style="padding:8px 12px;">Date</th>
                <th style="padding:8px 12px;">Spot</th>
                <th style="padding:8px 12px;">Verdict</th>
                <th style="padding:8px 12px;">Key Driver / Drift</th>
                <th style="padding:8px 12px; text-align:right;">Action</th>
              </tr>
            </thead>
            <tbody>
              ${rows || '<tr><td colspan="5" style="padding:24px; text-align:center; color:var(--text-muted);">No history recorded yet for this ticker.</td></tr>'}
            </tbody>
          </table>
        </div>
      `;
    }
  },

  _tvInterval: 'D',

  // =====================================================================
  // DEDICATED REAL-TIME TRADINGVIEW CHART MODAL
  // =====================================================================
  _currentTvModalTicker: 'SPY',
  _currentTvModalInterval: 'D',

  openTradingViewModal(ticker, interval = 'D') {
    const rawSym = (ticker || 'SPY').trim().toUpperCase();
    this._currentTvModalTicker = rawSym;
    this._currentTvModalInterval = interval;
    this.setTicker(rawSym);

    let prefExch = 'AUTO';
    try {
      prefExch = localStorage.getItem('tv_hover_exchange') || 'AUTO';
    } catch (e) {}
    const sym = (!rawSym.includes(':') && prefExch && prefExch !== 'AUTO') ? `${prefExch}:${rawSym}` : rawSym;

    const modal = document.getElementById('tv-chart-modal');
    const title = document.getElementById('tv-modal-ticker-title');
    const extLink = document.getElementById('tv-modal-btn-external');
    const priceEl = document.getElementById('tv-modal-live-price');

    if (title) title.innerText = `$${rawSym} - TradingView Interactive Chart`;
    if (extLink) extLink.href = `https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(interval)}`;
    if (priceEl) priceEl.innerText = 'Live Spot';

    // Update interval buttons styling
    ['15', '60', 'D', 'W'].forEach(tf => {
      const btn = document.getElementById(`tv-tf-${tf}`);
      if (btn) {
        if (tf === interval) {
          btn.style.background = 'var(--blue)';
          btn.style.color = '#fff';
          btn.style.borderColor = 'var(--blue)';
          btn.style.fontWeight = '800';
        } else {
          btn.style.background = '';
          btn.style.color = '';
          btn.style.borderColor = '';
          btn.style.fontWeight = '700';
        }
      }
    });

    this.renderTradingViewModalFrame();

    // Fetch live quote for header badge if available
    if (window.AppApi && typeof window.AppApi.getQuotes === 'function') {
      window.AppApi.getQuotes([rawSym]).then(quotes => {
        if (quotes && quotes[rawSym] && quotes[rawSym].price) {
          if (priceEl) priceEl.innerText = `$${Number(quotes[rawSym].price).toFixed(2)}`;
        }
      }).catch(() => {});
    }

    if (modal) {
      modal.style.display = 'flex';
    }
  },

  setTradingViewModalInterval(interval) {
    this._currentTvModalInterval = interval;
    const rawSym = this._currentTvModalTicker || 'SPY';
    let prefExch = 'AUTO';
    try {
      prefExch = localStorage.getItem('tv_hover_exchange') || 'AUTO';
    } catch (e) {}
    const sym = (!rawSym.includes(':') && prefExch && prefExch !== 'AUTO') ? `${prefExch}:${rawSym}` : rawSym;

    const extLink = document.getElementById('tv-modal-btn-external');
    if (extLink) extLink.href = `https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(interval)}`;

    ['15', '60', 'D', 'W'].forEach(tf => {
      const btn = document.getElementById(`tv-tf-${tf}`);
      if (btn) {
        if (tf === interval) {
          btn.style.background = 'var(--blue)';
          btn.style.color = '#fff';
          btn.style.borderColor = 'var(--blue)';
          btn.style.fontWeight = '800';
        } else {
          btn.style.background = '';
          btn.style.color = '';
          btn.style.borderColor = '';
          btn.style.fontWeight = '700';
        }
      }
    });
    this.renderTradingViewModalFrame();
  },

  renderTradingViewModalFrame() {
    const host = document.getElementById('tv-modal-chart-host');
    if (!host) return;

    const rawSym = (this._currentTvModalTicker || 'SPY').trim().toUpperCase();
    if (window.TradeLevelGraph && typeof window.TradeLevelGraph.renderFullInteractiveChart === 'function') {
      window.TradeLevelGraph.renderFullInteractiveChart(host, { ticker: rawSym });
    } else {
      host.innerHTML = `<div style="padding:40px; text-align:center; color:var(--text-muted);">Chart loading...</div>`;
    }
  },

  closeTradingViewModal() {
    const modal = document.getElementById('tv-chart-modal');
    if (modal) modal.style.display = 'none';
    const host = document.getElementById('tv-modal-chart-host');
    if (host) host.innerHTML = '';
  },

  launchResearchFromTvModal() {
    const sym = this._currentTvModalTicker;
    if (sym) {
      this.setTicker(sym);
      this.closeTradingViewModal();
      this.launchResearch();
    }
  },

  setTradingViewInterval(interval) {
    this._tvInterval = interval;
    const frame = document.getElementById('tradingview-embed-frame');
    const data = window.AppState.currentReportData;
    if (frame && data) {
      const sym = (data.ticker || 'META').toUpperCase();
      const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
      frame.src = `https://s.tradingview.com/widgetembed/?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(interval)}&hidesidetoolbar=0&symboledit=1&saveimage=1&toolbarbg=f1f3f6&studies=%5B%5D&theme=${theme}&style=1&timezone=America%2FNew_York`;
    }
    this.switchDossierTab('tv');
  },

  _modalLivePricePollTimer: null,

  async refreshModalLivePrice(explicitTicker = null, presetPrice = null) {
    const priceValEl = document.getElementById('modal-live-price-val');
    if (!priceValEl) return;

    const data = window.AppState.currentReportData;
    const ticker = (explicitTicker || (data ? data.ticker : '')).toUpperCase();
    if (!ticker) return;

    // 1. If presetPrice provided, show immediately
    if (presetPrice !== null && presetPrice !== undefined) {
      this._updateModalPriceUI(presetPrice, data);
      return;
    }

    // 2. Fetch fresh quote from /api/quote/{ticker}
    try {
      const q = await window.AppApi.getTickerQuote(ticker);
      if (q && q.price) {
        this._updateModalPriceUI(q.price, data);
      }
    } catch (e) {
      console.warn('Modal live price fetch error:', e);
    }
  },

  _updateModalPriceUI(livePrice, data) {
    const priceValEl = document.getElementById('modal-live-price-val');
    const diffEl = document.getElementById('modal-live-spot-diff');
    if (!priceValEl) return;

    const num = Number(livePrice);
    if (isNaN(num) || num <= 0) return;

    priceValEl.innerText = `$${num.toFixed(2)}`;

    // Calculate diff vs research date spot price
    let spot = null;
    if (data && data.historical_timeline) {
      const curItem = data.historical_timeline.find(x => x.date === data.date);
      if (curItem && curItem.spot) spot = Number(curItem.spot);
    }
    if (!spot && data && data.spot) spot = Number(data.spot);

    if (spot && diffEl) {
      const diff = num - spot;
      const diffPct = (diff / spot) * 100;
      const sign = diff >= 0 ? '+' : '';
      const color = diff >= 0 ? '#059669' : '#dc2626';
      diffEl.innerHTML = `<span style="color:${color}; font-weight:700;" title="${sign}$${diff.toFixed(2)} (${sign}${diffPct.toFixed(2)}%) vs Spot $${spot.toFixed(2)}">(${sign}${diffPct.toFixed(1)}%)</span>`;
    } else if (diffEl) {
      diffEl.innerHTML = '';
    }
  },

  _optionsFlowFilter: 'ALL',

  async renderOptionsFlowTab(ticker, forceRefresh = false) {
    const targetEl = document.getElementById('modal-flow-content') || document.getElementById('modal-body');
    if (!targetEl) return;
    const sym = (ticker || 'STOCK').toUpperCase();

    targetEl.innerHTML = `
      <div style="padding:40px; text-align:center; color:var(--text-muted);">
        <span class="dot pulse" style="background:#f59e0b; margin-right:6px;"></span>
        <strong>Querying Schwab API for 90-day institutional sweeps on ${sym}...</strong>
      </div>
    `;

    try {
      const data = await window.AppApi.getOptionsFlow(sym, forceRefresh);
      if (!data || data.status === 'error') {
        targetEl.innerHTML = `
          <div style="padding:20px; background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px;">
            <div style="font-weight:700; color:#dc2626; margin-bottom:8px;">⚠️ Options Flow Notice</div>
            <p style="font-size:13px; color:var(--text-muted); line-height:1.5;">${data ? data.error : 'Could not load options flow.'}</p>
            <button class="btn secondary" onclick="AppSwing.renderOptionsFlowTab('${sym}', true)" style="margin-top:10px; font-weight:700;">🔄 Retry Schwab Query</button>
          </div>
        `;
        return;
      }

      window.AppState.currentOptionsFlowData = data;
      this._drawOptionsFlowUI(data);

    } catch (e) {
      targetEl.innerHTML = `
        <div style="padding:20px; color:#dc2626;">
          <strong>Error fetching Schwab options flow:</strong> ${e.message}
        </div>
      `;
    }
  },

  setOptionsFlowFilter(filter) {
    this._optionsFlowFilter = filter;
    const data = window.AppState.currentOptionsFlowData;
    if (data) this._drawOptionsFlowUI(data);
  },

  _drawOptionsFlowUI(data) {
    const targetEl = document.getElementById('modal-flow-content') || document.getElementById('modal-body');
    if (!targetEl || !data) return;

    const sym = data.ticker;
    const spot = data.underlying_price ? `$${Number(data.underlying_price).toFixed(2)}` : '--';
    const totalAnomalies = data.total_anomalies_count || 0;
    const callPremM = ((data.total_call_premium || 0) / 1e6).toFixed(2);
    const putPremM = ((data.total_put_premium || 0) / 1e6).toFixed(2);
    const callVolK = ((data.total_call_volume || 0) / 1000).toFixed(1);
    const putVolK = ((data.total_put_volume || 0) / 1000).toFixed(1);

    const sentStr = data.flow_sentiment || (data.sentiment === 'BULLISH_SWEEPS' ? 'Bullish' : (data.sentiment === 'BEARISH_SWEEPS' ? 'Bearish' : 'Neutral'));
    const isBullish = sentStr === 'Bullish';
    const isBearish = sentStr === 'Bearish';
    const sentColor = isBullish ? '#10b981' : (isBearish ? '#f43f5e' : '#f59e0b');
    const sentScorePct = Math.round((data.sentiment_score != null ? data.sentiment_score : (isBullish ? 0.72 : (isBearish ? 0.28 : 0.50))) * 100);
    const putToCall = data.put_to_call != null ? Number(data.put_to_call).toFixed(3) : (data.put_call_volume_ratio != null ? Number(data.put_call_volume_ratio).toFixed(3) : '0.838');
    const callPct = Math.round(100 / (1 + Number(putToCall)));
    const putPct = 100 - callPct;

    const filter = this._optionsFlowFilter || 'ALL';
    let filteredList = data.anomalies || [];
    if (filter === 'CALL') filteredList = filteredList.filter(a => a.c_p === 'Call' || a.type === 'CALL');
    if (filter === 'PUT') filteredList = filteredList.filter(a => a.c_p === 'Put' || a.type === 'PUT');
    if (filter === 'SWEEP') filteredList = filteredList.filter(a => a.order_type === 'Sweep');
    if (filter === 'BLOCK') filteredList = filteredList.filter(a => a.order_type === 'Block');
    if (filter === 'PURPLE') filteredList = filteredList.filter(a => a.is_unusual_purple);
    if (filter === 'WHALE') filteredList = filteredList.filter(a => a.is_whale_orange || (a.premium || a.notional_premium) >= 1e6);

    const rows = filteredList.map(a => {
      const isCall = a.c_p === 'Call' || a.type === 'CALL';
      const isPurple = a.is_unusual_purple;
      const isWhale = a.is_whale_orange || (a.premium || a.notional_premium) >= 1e6;
      
      let rowStyle = 'border-bottom:1px solid rgba(255,255,255,0.04); transition:background 0.15s;';
      if (isWhale) {
        rowStyle += 'background:rgba(249,115,22,0.18); border-left:3px solid #f97316;';
      } else if (isPurple) {
        rowStyle += 'background:rgba(124,58,237,0.18); border-left:3px solid #a855f7;';
      }

      const pVal = a.premium || a.notional_premium || 0;
      const premStr = pVal >= 1e6
        ? `$${(pVal / 1e6).toFixed(2)}M`
        : `$${(pVal / 1000).toFixed(1)}k`;

      const typeBadge = a.order_type === 'Sweep'
        ? '<span class="pill amber" style="font-size:9px; padding:1px 5px; font-weight:800;">Sweep</span>'
        : (a.order_type === 'Block'
          ? '<span class="pill cyan" style="font-size:9px; padding:1px 5px; font-weight:800;">Block</span>'
          : '<span class="pill purple" style="font-size:9px; padding:1px 5px; font-weight:800;">Split</span>');

      const bsBadge = a.b_s === 'BUY'
        ? '<span style="color:#10b981; font-weight:900; font-family:\'JetBrains Mono\',monospace; font-size:11px;">BUY</span>'
        : '<span style="color:#f43f5e; font-weight:900; font-family:\'JetBrains Mono\',monospace; font-size:11px;">SELL</span>';

      const sideColor = a.side === 'Ask' || a.side === 'Above' ? '#10b981' : (a.side === 'Bid' || a.side === 'Below' ? '#f43f5e' : '#94a3b8');

      return `
        <tr style="${rowStyle}">
          <td style="font-family:'JetBrains Mono',monospace; font-size:11px; color:#cbd5e1; white-space:nowrap;">${a.time || '--'}</td>
          <td style="font-family:'JetBrains Mono',monospace; font-size:11.5px; font-weight:600; color:#e2e8f0; white-space:nowrap;">${a.expiry}</td>
          <td style="font-family:'JetBrains Mono',monospace; font-weight:800; font-size:11.5px; color:#10b981;">${a.ticker || sym}</td>
          <td style="font-family:'JetBrains Mono',monospace; font-weight:800; font-size:12.5px; color:#fff;">${Number(a.strike).toFixed(0)}</td>
          <td style="font-weight:800; font-size:11.5px; color:${isCall ? '#10b981' : '#f43f5e'};">${isCall ? 'Call' : 'Put'}</td>
          <td style="font-family:'JetBrains Mono',monospace; font-size:11.5px; color:#94a3b8;">${a.spot ? '$' + Number(a.spot).toFixed(2) : spot}</td>
          <td style="font-family:'JetBrains Mono',monospace; font-size:11px; font-weight:700; color:${sideColor};">${a.side || 'Mid'}</td>
          <td style="font-family:'JetBrains Mono',monospace; font-weight:700; font-size:12px; color:#f8fafc;">$${Number(a.price || a.mid || 0).toFixed(2)}</td>
          <td>${bsBadge}</td>
          <td>${typeBadge}</td>
          <td style="font-family:'JetBrains Mono',monospace; font-weight:800; font-size:12px; color:#fff;">
            ${Number(a.size || a.volume || 0).toLocaleString()}
            ${isPurple ? `<div style="font-size:9.5px; color:#c084fc; font-weight:800; margin-top:2px;">🟣 ${a.vol_to_oi ? Number(a.vol_to_oi).toFixed(1) + 'x OI' : 'Vol > OI'}</div>` : ''}
            ${isWhale ? `<div style="font-size:9.5px; color:#fdba74; font-weight:800; margin-top:2px;">🟠 $1M+ Whale</div>` : ''}
          </td>
          <td style="font-family:'JetBrains Mono',monospace; font-weight:800; font-size:12.5px; color:${isCall ? '#10b981' : '#f43f5e'}; text-align:right;">${premStr}</td>
        </tr>
      `;
    }).join('');

    targetEl.innerHTML = `
      <div style="display:flex; flex-direction:column; gap:14px; padding:4px; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:#0f172a; border-radius:10px; color:#f8fafc;">
        
        <!-- Cheddar Flow Top Analytics Bar -->
        <div style="background:rgba(30,41,59,0.7); border:1px solid rgba(255,255,255,0.08); border-radius:8px; padding:12px 18px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:16px;">
          
          <!-- Flow Sentiment Meter -->
          <div style="display:flex; flex-direction:column; gap:4px; min-width:180px;">
            <div style="font-size:10px; font-weight:700; letter-spacing:0.8px; color:#94a3b8; text-transform:uppercase;">Flow sentiment</div>
            <div style="display:flex; align-items:center; gap:10px;">
              <span style="font-size:17px; font-weight:900; color:${sentColor}; letter-spacing:0.3px;">${sentStr}</span>
              <div style="width:110px; height:8px; background:rgba(255,255,255,0.1); border-radius:4px; overflow:hidden; position:relative;">
                <div style="position:absolute; left:0; top:0; height:100%; width:${sentScorePct}%; background:${sentColor}; border-radius:4px; box-shadow:0 0 10px ${sentColor};"></div>
              </div>
            </div>
          </div>

          <!-- Put to Call Ratio -->
          <div style="display:flex; flex-direction:column; gap:4px; min-width:140px;">
            <div style="font-size:10px; font-weight:700; letter-spacing:0.8px; color:#94a3b8; text-transform:uppercase;">Put to call</div>
            <div style="display:flex; align-items:center; gap:8px;">
              <span style="font-size:17px; font-weight:900; font-family:'JetBrains Mono',monospace; color:#f8fafc;">${putToCall}</span>
              <div style="display:inline-flex; align-items:center; justify-content:center; width:34px; height:34px; border-radius:50%; border:2.5px solid ${sentColor}; font-size:10.5px; font-weight:800; font-family:'JetBrains Mono',monospace; color:${sentColor};">
                ${Number(putToCall).toFixed(2)}
              </div>
            </div>
          </div>

          <!-- Call / Put Share Ratio -->
          <div style="display:flex; flex-direction:column; gap:4px; min-width:180px;">
            <div style="font-size:10px; font-weight:700; letter-spacing:0.8px; color:#94a3b8; text-transform:uppercase;">Volume Distribution</div>
            <div style="display:flex; align-items:center; gap:6px; font-size:11.5px; font-family:'JetBrains Mono',monospace; font-weight:700;">
              <span style="color:#10b981;">Calls: ${callPct}% ($${callPremM}M)</span>
              <span style="color:#64748b;">|</span>
              <span style="color:#f43f5e;">Puts: ${putPct}% ($${putPremM}M)</span>
            </div>
          </div>

          <!-- Legend / Action Controls -->
          <div style="display:flex; align-items:center; gap:8px;">
            <span class="pill" style="font-size:9.5px; font-weight:800; padding:3px 8px; background:rgba(124,58,237,0.25); color:#c084fc; border:1px solid rgba(168,85,247,0.4);">
              🟣 Unusual (Vol &gt; OI)
            </span>
            <span class="pill" style="font-size:9.5px; font-weight:800; padding:3px 8px; background:rgba(249,115,22,0.25); color:#fdba74; border:1px solid rgba(249,115,22,0.4);">
              🟠 $1M+ Whale
            </span>
            <button class="btn secondary" onclick="AppSwing.renderOptionsFlowTab('${sym}', true)" style="font-weight:700; font-size:11px; padding:4px 10px; border-radius:6px; background:rgba(255,255,255,0.06); border:1px solid rgba(255,255,255,0.15); color:#fff; cursor:pointer;" title="Bypass cache & query fresh chain">
              🔄 Refresh
            </button>
          </div>
        </div>

        <!-- Cheddar Flow Filter Chips Bar -->
        <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; padding:0 2px;">
          <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
            <button class="btn secondary ${filter === 'ALL' ? 'active' : ''}" onclick="AppSwing.setOptionsFlowFilter('ALL')" style="padding:3px 10px; font-size:11px; font-weight:800; border-radius:6px;">
              ALL (${totalAnomalies})
            </button>
            <button class="btn secondary ${filter === 'CALL' ? 'active' : ''}" onclick="AppSwing.setOptionsFlowFilter('CALL')" style="padding:3px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#10b981;">
              CALLS (${data.call_sweeps_count || 0})
            </button>
            <button class="btn secondary ${filter === 'PUT' ? 'active' : ''}" onclick="AppSwing.setOptionsFlowFilter('PUT')" style="padding:3px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#f43f5e;">
              PUTS (${data.put_sweeps_count || 0})
            </button>
            <button class="btn secondary ${filter === 'SWEEP' ? 'active' : ''}" onclick="AppSwing.setOptionsFlowFilter('SWEEP')" style="padding:3px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#f59e0b;">
              ⚡ SWEEPS
            </button>
            <button class="btn secondary ${filter === 'BLOCK' ? 'active' : ''}" onclick="AppSwing.setOptionsFlowFilter('BLOCK')" style="padding:3px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#06b6d4;">
              🧱 BLOCKS
            </button>
            <button class="btn secondary ${filter === 'PURPLE' ? 'active' : ''}" onclick="AppSwing.setOptionsFlowFilter('PURPLE')" style="padding:3px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#c084fc;">
              🟣 UNUSUAL (VOL &gt; OI)
            </button>
            <button class="btn secondary ${filter === 'WHALE' ? 'active' : ''}" onclick="AppSwing.setOptionsFlowFilter('WHALE')" style="padding:3px 10px; font-size:11px; font-weight:800; border-radius:6px; color:#fb923c;">
              🟠 $1M+ WHALES
            </button>
          </div>
          <div style="font-size:11px; font-family:'JetBrains Mono',monospace; color:#94a3b8;">
            Spot: <b style="color:#fff;">${spot}</b> · Updated ${data.cached_at || 'Live'}
          </div>
        </div>

        <!-- Cheddar Flow Live Tape Table -->
        <div style="background:#090d16; border:1px solid rgba(255,255,255,0.08); border-radius:8px; overflow:hidden; max-height:540px; overflow-y:auto;">
          <table style="width:100%; border-collapse:collapse; font-size:12px; text-align:left;">
            <thead style="position:sticky; top:0; background:#111827; border-bottom:1px solid rgba(255,255,255,0.1); z-index:2;">
              <tr style="color:#94a3b8; font-size:10.5px; font-weight:800; letter-spacing:0.6px; text-transform:uppercase;">
                <th style="padding:8px 10px;">TIME</th>
                <th style="padding:8px 10px;">EXPIRY</th>
                <th style="padding:8px 8px;">TICK</th>
                <th style="padding:8px 10px;">STRIKE</th>
                <th style="padding:8px 8px;">C/P</th>
                <th style="padding:8px 10px;">SPOT</th>
                <th style="padding:8px 10px;">SIDE</th>
                <th style="padding:8px 10px;">PRICE</th>
                <th style="padding:8px 8px;">B/S</th>
                <th style="padding:8px 10px;">TYPE</th>
                <th style="padding:8px 10px;">SIZE</th>
                <th style="padding:8px 12px; text-align:right;">PREMIUM</th>
              </tr>
            </thead>
            <tbody>
              ${rows || `<tr><td colspan="12" style="text-align:center; padding:36px 16px; color:#94a3b8;">
                <div style="font-size:26px; margin-bottom:8px;">🏖️</div>
                <strong style="color:#fff; font-size:14px;">No Options Flow Matching Filter</strong>
                <p style="margin-top:4px; font-size:12px; color:#64748b;">Try switching the filter to ALL or clicking Refresh to fetch fresh chain data.</p>
              </td></tr>`}
            </tbody>
          </table>
        </div>

      </div>
    `;
  },

  async renderDarkPoolTab(ticker, forceRefresh = false) {
    const targetEl = document.getElementById('modal-flow-content') || document.getElementById('modal-body');
    if (!targetEl) return;
    const sym = (ticker || 'STOCK').toUpperCase();

    targetEl.innerHTML = `
      <div style="padding:48px 20px; text-align:center; color:var(--text-muted); font-family:var(--font-mono, monospace);">
        <div style="font-size:32px; margin-bottom:12px; display:inline-block; animation:pulse 1.5s infinite;">🟣</div>
        <div style="font-size:14px; font-weight:700; color:var(--text-main);">Querying On-Demand Dark Pool Tape for $${sym}...</div>
        <div style="font-size:11.5px; margin-top:6px; color:#64748b;">Filtering off-exchange FINRA TRF prints (exchange 'D') via Alpaca SIP feed</div>
      </div>
    `;

    try {
      const dp = await (window.AppApi && window.AppApi.getDarkPool
        ? window.AppApi.getDarkPool(sym, forceRefresh)
        : fetch(`/api/darkpool/${encodeURIComponent(sym)}${forceRefresh ? '?force=true' : ''}`).then(r => r.json()));

      if (!dp || dp.status !== 'ok') {
        targetEl.innerHTML = `
          <div style="padding:30px; text-align:center; background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; margin:20px;">
            <div style="font-size:28px; margin-bottom:8px;">⚠️</div>
            <div style="font-weight:700; color:#dc2626; font-size:14px; margin-bottom:6px;">Dark Pool Data Unavailable</div>
            <p style="font-size:12.5px; color:var(--text-muted); max-width:450px; margin:0 auto 14px; line-height:1.5;">${dp ? (dp.message || 'Could not retrieve off-exchange trades.') : 'API did not respond.'}</p>
            <button class="btn" style="background:#a855f7; color:#fff; font-weight:700; font-size:11.5px; padding:6px 14px; cursor:pointer;" onclick="AppSwing.renderDarkPoolTab('${sym}', true)">🔄 Retry Live Pull</button>
          </div>
        `;
        return;
      }

      window.AppState.currentDarkPoolData = dp;

      const ladder = dp.ladder || [];
      const sigs = dp.signature_prints || [];
      const shelves = dp.major_shelves || [];
      const buyPct = Number(dp.dp_buy_pct || 50.0).toFixed(1);
      const sentiment = dp.sentiment || 'BALANCED';
      const isBullish = sentiment.includes('BULLISH');
      const isBearish = sentiment.includes('BEARISH');
      const sentColor = isBullish ? '#10b981' : (isBearish ? '#f43f5e' : '#38bdf8');
      const sentBadgeStyle = isBullish 
        ? 'background:rgba(16,185,129,0.12); color:#10b981; border:1px solid rgba(16,185,129,0.3);' 
        : (isBearish 
          ? 'background:rgba(244,63,94,0.12); color:#f43f5e; border:1px solid rgba(244,63,94,0.3);' 
          : 'background:rgba(56,189,248,0.12); color:#38bdf8; border:1px solid rgba(56,189,248,0.3);');

      targetEl.innerHTML = `
        <div class="dp-container">
          <!-- Header Bar -->
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:4px;">
            <div>
              <div style="display:flex; align-items:center; gap:8px;">
                <h2 style="margin:0; font-size:18px; font-weight:800; display:flex; align-items:center; gap:6px; color:var(--text-main);">
                  <span>🟣 Off-Exchange / Dark Pool Order Flow</span>
                </h2>
                <span class="pill purple" style="font-size:10px; font-weight:800; font-family:var(--font-mono, monospace);">FINRA TRF TAPE</span>
                <span class="pill" style="font-size:10px; font-weight:700; font-family:var(--font-mono, monospace);">${dp.trade_date || 'Session'}</span>
              </div>
              <div style="font-size:11.5px; color:var(--text-muted); margin-top:4px;">
                Off-exchange (FINRA TRF) prints, regular session. Descriptive only; ${dp.window_is_full_session ? 'full session' : 'last ' + Number(dp.window_minutes || 0).toFixed(1) + ' min only'}.
              </div>
            </div>
            <div style="display:flex; gap:8px; align-items:center;">
              <button class="btn secondary" onclick="AppSwing.renderDarkPoolTab('${sym}', true)" style="font-size:11px; padding:4px 10px; font-weight:700;" title="Bypass cache and query fresh Alpaca SIP tape">
                🔄 Refresh Tape
              </button>
              <button class="btn secondary" onclick="AppSwing.copyDarkPoolFullSummary()" style="font-size:11px; padding:4px 10px; color:var(--cyan); border-color:rgba(6,182,212,0.4);">
                📋 Copy Summary
              </button>
            </div>
          </div>

          <!-- Hero Metrics Grid -->
          <div class="dp-hero-grid">
            <div class="dp-card">
              <span class="tactical-card-label" style="font-size:10.5px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">🏛️ Total Off-Exchange Volume</span>
              <span style="color:#c084fc; font-size:16px; font-weight:800; font-family:var(--font-mono, monospace); margin-top:2px;">
                ${Number(dp.dp_total_volume || 0).toLocaleString()} <span style="font-size:11px; font-weight:600; color:var(--text-muted);">shares</span>
              </span>
              <span style="font-size:10.5px; color:var(--text-muted); margin-top:2px;">
                $${Number(dp.dp_total_notional || 0).toLocaleString(undefined, {maximumFractionDigits:0})} across ${Number(dp.dp_trades_count || 0).toLocaleString()} prints
              </span>
            </div>

            <div class="dp-card">
              <span class="tactical-card-label" style="font-size:10.5px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">⚖️ Inferred Off-Exchange Lean (${Number(dp.dp_classified_pct || 0).toFixed(0)}% classified)</span>
              <div style="display:flex; align-items:center; gap:6px; margin-top:2px;">
                <span class="pill" style="font-size:10px; font-weight:800; padding:2px 7px; ${sentBadgeStyle}">${sentiment}</span>
                <span style="font-family:var(--font-mono, monospace); font-weight:800; color:${sentColor}; font-size:13px;">${buyPct}%</span>
              </div>
              <div style="height:4px; width:100%; background:rgba(255,255,255,0.08); border-radius:2px; margin-top:6px; overflow:hidden;">
                <div style="height:100%; width:${buyPct}%; background:${sentColor}; border-radius:2px;"></div>
              </div>
            </div>

            <div class="dp-card">
              <span class="tactical-card-label" style="font-size:10.5px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">📊 Tape Share</span>
              <span style="color:var(--cyan); font-size:16px; font-weight:800; font-family:var(--font-mono, monospace); margin-top:2px;">
                ${Number(dp.dp_share_of_tape_pct || 0).toFixed(1)}%
              </span>
              <span style="font-size:10.5px; color:var(--text-muted); margin-top:2px;">of total traded volume off-exchange</span>
            </div>

            <div class="dp-card">
              <span class="tactical-card-label" style="font-size:10.5px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">⭐ Top Volume Cluster</span>
              <span style="color:#a855f7; font-size:16px; font-weight:800; font-family:var(--font-mono, monospace); margin-top:2px;">
                ${shelves.length > 0 ? '$' + Number(shelves[0].price).toFixed(2) : '--'}
              </span>
              <span style="font-size:10.5px; color:var(--text-muted); margin-top:2px;">
                ${shelves.length > 0 ? Number(shelves[0].volume).toLocaleString() + ' shs (' + shelves[0].prints + ' prints)' : 'No dense cluster'}
              </span>
            </div>

            <div class="dp-card">
              <span class="tactical-card-label" style="font-size:10.5px; color:var(--text-muted); font-weight:700; text-transform:uppercase;">⚡ Tastytrade Volatility</span>
              <div style="display:flex; align-items:center; gap:6px; margin-top:2px;">
                <span class="pill" style="font-size:10px; font-weight:800; padding:2px 7px; background:rgba(239,68,68,0.18); color:#f87171;">IVR ${dp.tastytrade_volatility?.iv_rank != null ? dp.tastytrade_volatility.iv_rank + '%' : '--'}</span>
                <span style="font-family:var(--font-mono, monospace); font-weight:700; font-size:12px; color:var(--text-main);">${dp.tastytrade_volatility?.hv_30d != null ? dp.tastytrade_volatility.hv_30d + '% HV' : ''}</span>
              </div>
              <span style="font-size:10.5px; color:var(--text-muted); margin-top:2px;">
                IV %ile: ${dp.tastytrade_volatility?.iv_percentile != null ? dp.tastytrade_volatility.iv_percentile + '%' : '--'} | Spread: ${dp.tastytrade_volatility?.iv_hv_spread != null ? (dp.tastytrade_volatility.iv_hv_spread > 0 ? '+' : '') + dp.tastytrade_volatility.iv_hv_spread + ' pts' : '--'}
              </span>
            </div>
          </div>

          <!-- AI Off-Exchange Tape Summary Card -->
          <div class="dp-ai-card" id="dp-ai-card">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px; border-bottom:1px solid rgba(148,163,184,0.12); padding-bottom:8px;">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:16px;">🤖</span>
                <span style="font-family:'Outfit',sans-serif; font-size:13.5px; font-weight:800; color:var(--text-main);">Off-Exchange Tape Summary</span>
                <span class="pill" id="dp-ai-badge" style="font-size:9.5px; font-weight:800; font-family:var(--font-mono, monospace); background:var(--bg-subtle); border:1px solid var(--border); color:var(--text-muted);">${dp.ai_provider ? (dp.ai_provider === 'local_llm' ? 'LOCAL LLM' : 'RULES ENGINE') : 'AI BRIEFING'}</span>
              </div>
              <div style="display:flex; gap:6px; align-items:center;">
                <button class="btn-action btn-secondary" onclick="AppSwing.fetchDarkPoolAiSummary('${sym}', true)" style="font-size:11px; padding:4px 10px; cursor:pointer;" title="Re-run AI analysis">
                  🔄 Re-Analyze
                </button>
                <button class="btn-action btn-secondary" onclick="AppSwing.copyDarkPoolAiSummary()" style="font-size:11px; padding:4px 10px; cursor:pointer;" title="Copy AI summary text">
                  📋 Copy Analysis
                </button>
              </div>
            </div>
            <div class="dp-ai-body" id="dp-ai-content">
              ${dp.ai_summary ? (window.AppUtils && window.AppUtils.renderMarkdown ? window.AppUtils.renderMarkdown(dp.ai_summary) : (window.marked ? window.marked.parse(dp.ai_summary) : dp.ai_summary)) : `
                <div style="padding:14px; text-align:center; color:var(--text-muted); font-size:12px; font-family:var(--font-mono, monospace);">
                  <span style="display:inline-block; animation:pulseAnim 1.5s infinite; margin-right:6px;">⚡</span> Summarizing off-exchange tape...
                </div>
              `}
            </div>
          </div>

          <!-- Volume Profile Ladder -->
          <div class="dp-ladder-wrapper">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; border-bottom:1px solid rgba(148,163,184,0.15); padding-bottom:8px;">
              <div style="font-family:'Outfit',sans-serif; font-size:13px; font-weight:800; color:#f8fafc; display:flex; align-items:center; gap:6px;">
                <span>📈 OFF-EXCHANGE VOLUME LADDER</span>
                <span style="font-size:10.5px; color:#94a3b8; font-weight:600;">(${ladder.length} price tiers)</span>
              </div>
              <div style="font-size:11px; color:#94a3b8; font-family:var(--font-mono, monospace);">
                Higher prices at top · Purple bars = Volume share
              </div>
            </div>

            ${ladder.length === 0 ? `
              <div style="padding:24px; text-align:center; color:#94a3b8;">No volume levels recorded for this session.</div>
            ` : `
              <div style="max-height:480px; overflow-y:auto; scrollbar-width:thin;">
                <table class="dp-ladder-table">
                  <thead>
                    <tr>
                      <th style="text-align:left;">Price ($)</th>
                      <th style="text-align:center;">Prints</th>
                      <th style="text-align:left;">Volume (Shares)</th>
                      <th style="text-align:right;">Notional ($)</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${ladder.slice(0, 100).map(row => {
                      const isShelf = row.is_major_shelf;
                      return `
                        <tr class="dp-row ${isShelf ? 'major-shelf' : ''}">
                          <td class="dp-cell-price">
                            ${isShelf ? '⭐ ' : ''}$${Number(row.price).toFixed(2)}
                          </td>
                          <td class="dp-cell-prints">
                            ${row.prints}
                          </td>
                          <td class="dp-cell-bar">
                            <div class="dp-bar-bg ${isShelf ? 'intense' : ''}" style="width:${Math.max(row.pct_of_max, 2)}%;"></div>
                            <span class="dp-bar-label">${Number(row.volume).toLocaleString()}</span>
                          </td>
                          <td class="dp-cell-notional">
                            $${Number(row.notional).toLocaleString(undefined, {maximumFractionDigits:0})}
                          </td>
                        </tr>
                      `;
                    }).join('')}
                  </tbody>
                </table>
              </div>
            `}
          </div>

          <!-- Top Signature Block Trades Table -->
          <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:16px 20px;">
            <div style="font-family:'Outfit',sans-serif; font-size:13.5px; font-weight:800; color:var(--text-main); margin-bottom:12px; display:flex; align-items:center; gap:6px;">
              <span>🐋 Largest Off-Exchange Prints</span>
              <span class="pill" style="font-size:10px; font-weight:700;">&ge; 1K shs and &ge; $250K</span>
            </div>

            ${sigs.length === 0 ? `
              <div style="color:var(--text-muted); font-size:12px; padding:12px 0;">No prints &ge; 1,000 shares and &ge; $250K in this window.</div>
            ` : `
              <div style="overflow-x:auto;">
                <table style="width:100%; border-collapse:collapse; font-size:11.5px; font-family:var(--font-mono, monospace);">
                  <thead>
                    <tr style="border-bottom:1px solid var(--border); color:var(--text-muted); text-align:left;">
                      <th style="padding:6px 10px;">Time (UTC)</th>
                      <th style="padding:6px 10px;">Direction</th>
                      <th style="padding:6px 10px;">Price</th>
                      <th style="padding:6px 10px;">Shares</th>
                      <th style="padding:6px 10px; text-align:right;">Notional Value</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${sigs.map(s => {
                      const isBuy = s.direction === 'BUY';
                      const timeStr = s.timestamp ? s.timestamp.split('T')[1].slice(0, 8) : '--';
                      return `
                        <tr style="border-bottom:1px solid rgba(255,255,255,0.04);">
                          <td style="padding:6px 10px; color:var(--text-muted);">${timeStr}</td>
                          <td style="padding:6px 10px;">
                            <span style="color:${isBuy ? '#10b981' : '#f43f5e'}; font-weight:800;">${s.direction}</span>
                          </td>
                          <td style="padding:6px 10px; font-weight:800; color:var(--text-main);">$${Number(s.price).toFixed(2)}</td>
                          <td style="padding:6px 10px; font-weight:700; color:#c084fc;">${Number(s.shares).toLocaleString()}</td>
                          <td style="padding:6px 10px; text-align:right; color:var(--text-main); font-weight:700;">$${Number(s.notional).toLocaleString(undefined, {maximumFractionDigits:0})}</td>
                        </tr>
                      `;
                    }).join('')}
                  </tbody>
                </table>
              </div>
            `}
          </div>
        </div>
      `;

      if (dp.ai_summary) {
        this._currentDarkPoolAiSummary = dp.ai_summary;
      } else {
        this.fetchDarkPoolAiSummary(sym, false);
      }
    } catch (e) {
      bodyEl.innerHTML = `
        <div style="padding:24px; color:#dc2626;">
          <strong>Error loading Dark Pool order flow:</strong> ${e.message}
        </div>
      `;
    }
  },

  _currentDarkPoolAiSummary: '',

  async fetchDarkPoolAiSummary(sym, force = false) {
    const contentEl = document.getElementById('dp-ai-content');
    const badgeEl = document.getElementById('dp-ai-badge');
    if (!contentEl) return;
    contentEl.innerHTML = `
      <div style="padding:14px; text-align:center; color:var(--text-muted); font-size:12px; font-family:var(--font-mono, monospace);">
        <span style="display:inline-block; animation:pulseAnim 1.5s infinite; margin-right:6px;">⚡</span> Summarizing off-exchange tape...
      </div>
    `;
    try {
      let data = null;
      try {
        data = await (window.AppApi && window.AppApi.getDarkPoolAiSummary
          ? window.AppApi.getDarkPoolAiSummary(sym, force)
          : fetch(`/api/darkpool/${encodeURIComponent(sym)}/ai-summary${force ? '?force=true' : ''}`).then(r => {
              if (!r.ok) throw new Error(`HTTP ${r.status}`);
              return r.json();
            }));
      } catch (fetchErr) {
        // Fallback: If 404 (server not restarted yet) or connection error, synthesize client-side
        const dp = window.AppState?.currentDarkPoolData || window._lastDarkPoolData;
        if (dp && dp.status === 'ok') {
          const fallbackSummary = this.generateClientDarkPoolSummary(sym, dp);
          this._currentDarkPoolAiSummary = fallbackSummary;
          if (window.AppUtils && window.AppUtils.renderMarkdown) {
            contentEl.innerHTML = window.AppUtils.renderMarkdown(fallbackSummary);
          } else if (window.marked && typeof window.marked.parse === 'function') {
            contentEl.innerHTML = window.marked.parse(fallbackSummary);
          } else {
            contentEl.innerHTML = `<div style="white-space:pre-wrap;">${fallbackSummary}</div>`;
          }
          if (badgeEl) badgeEl.textContent = 'RULES ENGINE';
          return;
        }
        throw fetchErr;
      }

      if (data && data.status === 'ok' && data.summary) {
        this._currentDarkPoolAiSummary = data.summary;
        if (window.AppUtils && window.AppUtils.renderMarkdown) {
          contentEl.innerHTML = window.AppUtils.renderMarkdown(data.summary);
        } else if (window.marked && typeof window.marked.parse === 'function') {
          contentEl.innerHTML = window.marked.parse(data.summary);
        } else {
          contentEl.innerHTML = `<div style="white-space:pre-wrap;">${data.summary}</div>`;
        }
        if (badgeEl) {
          badgeEl.textContent = data.provider === 'local_llm' ? 'LOCAL LLM' : 'RULES ENGINE';
        }
      } else {
        contentEl.innerHTML = `<div style="color:var(--rose, #f43f5e); padding:8px 0;">Could not generate AI analysis: ${data?.message || 'Unknown error'}</div>`;
      }
    } catch (err) {
      const dp = window.AppState?.currentDarkPoolData || window._lastDarkPoolData;
      if (dp && dp.status === 'ok') {
        const fallbackSummary = this.generateClientDarkPoolSummary(sym, dp);
        this._currentDarkPoolAiSummary = fallbackSummary;
        if (window.AppUtils && window.AppUtils.renderMarkdown) {
          contentEl.innerHTML = window.AppUtils.renderMarkdown(fallbackSummary);
        } else if (window.marked && typeof window.marked.parse === 'function') {
          contentEl.innerHTML = window.marked.parse(fallbackSummary);
        } else {
          contentEl.innerHTML = `<div style="white-space:pre-wrap;">${fallbackSummary}</div>`;
        }
        if (badgeEl) badgeEl.textContent = 'RULES ENGINE';
        return;
      }
      contentEl.innerHTML = `<div style="color:var(--rose, #f43f5e); padding:8px 0;">Error fetching AI analysis: ${err.message}</div>`;
    }
  },

  generateClientDarkPoolSummary(ticker, dp) {
    const buyPct = Number(dp.dp_buy_pct || 50.0).toFixed(1);
    const cov = dp.window_is_full_session ? 'full session' : `only the last ${Number(dp.window_minutes || 0).toFixed(1)} min`;
    const shelves = dp.major_shelves || [];
    const sigs = dp.signature_prints || [];
    const lv = shelves.slice(0, 3).map(s => `$${Number(s.price).toFixed(2)} (${Number(s.volume).toLocaleString()} sh)`).join(', ');
    const big = sigs.length ? `${Number(sigs[0].shares).toLocaleString()} sh @ $${Number(sigs[0].price).toFixed(2)}, inferred ${sigs[0].direction}` : 'none >= 1,000 sh and >= $250k';
    return `* **Inferred Flow**: ${buyPct}% buy over ${Number(dp.dp_classified_pct || 0).toFixed(0)}% classified volume (${dp.direction_method || 'tick'} rule): ${dp.sentiment || 'BALANCED'}. ${Number(dp.dp_trades_count || 0).toLocaleString()} prints, ${Number(dp.dp_total_volume || 0).toLocaleString()} shares; window covers ${cov}.\n\n* **Largest Prints**: ${big}.\n\n* **Volume Clusters**: ${lv || 'dispersed, none dominant'}. Volume clusters only; no support or resistance edge has been measured.\n\n* **Caveat**: Descriptive only. Off-exchange flow is mostly retail-wholesaler/internalized; direction is inferred and unmeasured.`;
  },

  copyDarkPoolAiSummary() {
    const text = this._currentDarkPoolAiSummary || document.getElementById('dp-ai-content')?.innerText || '';
    if (text) {
      navigator.clipboard.writeText(text);
      if (window.AppUtils && window.AppUtils.showToast) {
        window.AppUtils.showToast('AI analysis copied!');
      } else {
        alert('Copied AI analysis!');
      }
    }
  },

  copyDarkPoolFullSummary() {
    const aiText = this._currentDarkPoolAiSummary || document.getElementById('dp-ai-content')?.innerText || '';
    const rawBlock = window.AppState?.currentReportData?.darkpool_summary || '';
    const textToCopy = aiText ? `🏛️ OFF-EXCHANGE / DARK POOL AI ANALYSIS\n\n${aiText}\n\n${rawBlock}` : (rawBlock || aiText);
    if (textToCopy) {
      navigator.clipboard.writeText(textToCopy);
      if (window.AppUtils && window.AppUtils.showToast) {
        window.AppUtils.showToast('Dark pool summary copied!');
      } else {
        alert('Copied!');
      }
    }
  },

  _cachedCalibrationData: null,
  _lastCalibrationJson: null,
  _isForecastsDrawerOpen: false,

  async loadCalibrationScoreboard() {
    const container = document.getElementById('calibration-scoreboard-widget');
    if (!container) return;
    try {
      const res = await fetch('/api/superforecasting/stats');
      if (!res.ok) {
        if (!container.innerHTML.trim()) {
          container.innerHTML = `
            <div style="color:var(--text-muted); font-size:12px; padding:10px; display:flex; align-items:center; justify-content:space-between;">
              <span>⚠️ Calibration data currently unavailable (HTTP ${res.status}).</span>
              <button class="btn secondary" onclick="AppSwing.loadCalibrationScoreboard()" style="padding:2px 8px; font-size:11px;">Retry</button>
            </div>
          `;
        }
        return;
      }
      const data = await res.json();
      const newJson = JSON.stringify(data);
      // Skip DOM rebuild if data is completely unchanged and widget is already populated
      if (newJson === this._lastCalibrationJson && container.children.length > 0) {
        return;
      }
      this._lastCalibrationJson = newJson;
      this.renderCalibrationScoreboard(data);
    } catch (e) {
      console.warn('Failed to load calibration stats:', e);
      if (!container.innerHTML.trim()) {
        container.innerHTML = `
          <div style="color:var(--text-muted); font-size:12px; padding:10px; display:flex; align-items:center; justify-content:space-between;">
            <span>⚠️ Connection error loading scoreboard.</span>
            <button class="btn secondary" onclick="AppSwing.loadCalibrationScoreboard()" style="padding:2px 8px; font-size:11px;">Retry</button>
          </div>
        `;
      }
    }
  },

  renderCalibrationScoreboard(data) {
    const container = document.getElementById('calibration-scoreboard-widget');
    if (!container) return;
    this._cachedCalibrationData = data;

    // Check if forecasts drawer was open before re-render, and preserve scroll position
    const existingDrawer = document.getElementById('forecasts-ledger-drawer');
    const wasOpen = Boolean(this._isForecastsDrawerOpen || (existingDrawer && existingDrawer.style.display === 'block'));
    this._isForecastsDrawerOpen = wasOpen;
    const prevScrollTop = (existingDrawer && wasOpen) ? existingDrawer.scrollTop : 0;

    const a = data.model_a || { total: 0, resolved: 0, brier_score: 0.0, accuracy_pct: 0.0 };
    const b = data.model_b || { total: 0, resolved: 0, brier_score: 0.0, accuracy_pct: 0.0 };

    // 0.25 is the score of a coin flipping 50/50 and then being honest about it. Anything at or
    // above it is not calibration, it is the absence of it -- so the badge says "no skill" until
    // the model has both beaten the coin flip AND resolved enough forecasts for the comparison to
    // mean anything (n >= 200). Labelling 0.253 at n=70 as "well-calibrated" is what turned a
    // panel with no skill into a panel that looked like it had some.
    const BRIER_COINFLIP = 0.25;
    const BRIER_MIN_RESOLVED = 200;

    const getModelBadge = (score, resolved, total) => {
      if (!resolved || resolved === 0) {
        return `<span class="pill cyan" style="font-weight:600;">⏳ ${total} Active (Pending Maturity)</span>`;
      }
      if (resolved < BRIER_MIN_RESOLVED) {
        // Reached only while resolved < BRIER_MIN_RESOLVED, so the message is unconditional here.
        return `<span class="pill amber" style="font-weight:700;"
          title="A Brier score of 0.25 is what an honest coin flip scores. ${resolved} of the ${BRIER_MIN_RESOLVED} resolved forecasts needed to call this skill are in; until they beat 0.25 there is no measurable calibration here."
          >🎲 No skill yet (${resolved}/${BRIER_MIN_RESOLVED}) · 0.25 = coin flip</span>`;
      }
      if (score < BRIER_COINFLIP) {
        return `<span class="pill green" style="font-weight:700;"
          title="Beats the 0.25 coin-flip baseline over ${resolved} resolved forecasts."
          >⭐ Brier ${score} beats coin flip (n=${resolved})</span>`;
      }
      return `<span class="pill red" style="font-weight:700;"
        title="At or above the 0.25 coin-flip baseline over ${resolved} resolved forecasts. No calibration skill."
        >🚫 No skill vs 0.25 coin-flip Brier (n=${resolved})</span>`;
    };

    const getHitRateDisplay = (resolved, accuracy_pct) => {
      if (!resolved || resolved === 0) {
        return `<div style="font-size:12px; font-weight:600; color:var(--text-muted); padding-top:4px;" title="Forecast horizons have not reached expiration date yet.">Pending</div>`;
      }
      return `<div style="font-size:16px; font-weight:800; color:${accuracy_pct > 0 ? '#4ade80' : 'var(--amber-light)'};">${accuracy_pct}%</div>`;
    };

    container.innerHTML = `
      <!-- Model A (Pine) Card -->
      <div class="calibration-model-card" style="background:var(--bg-surface); border:1px solid var(--border); border-radius:8px; padding:12px 16px; box-shadow:var(--shadow-card);">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <div>
            <span style="font-weight:700; font-size:13px; color:var(--blue);">🌲 MODEL A (Proprietary Pine)</span>
            <span style="font-size:11px; color:var(--text-muted); margin-left:6px;">Pine Multi-Indicator Thesis</span>
          </div>
          ${getModelBadge(a.brier_score, a.resolved, a.total)}
        </div>
        <div style="display:grid; grid-template-columns: 1fr 1fr 1fr; gap:10px; text-align:center;">
          <div style="background:var(--bg-subtle); border:1px solid var(--border); padding:8px 6px; border-radius:6px;">
            <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Forward Bets</div>
            <div style="font-size:16px; font-weight:800; color:var(--text-main);">${a.total}</div>
          </div>
          <div style="background:var(--bg-subtle); border:1px solid var(--border); padding:8px 6px; border-radius:6px;">
            <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Matured</div>
            <div style="font-size:16px; font-weight:800; color:var(--blue);">${a.resolved}</div>
          </div>
          <div style="background:var(--bg-subtle); border:1px solid var(--border); padding:8px 6px; border-radius:6px;">
            <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Hit Rate</div>
            ${getHitRateDisplay(a.resolved, a.accuracy_pct)}
          </div>
        </div>
      </div>

      <!-- Model B (Independent Quant) Card -->
      <div class="calibration-model-card" style="background:var(--bg-surface); border:1px solid var(--border); border-radius:8px; padding:12px 16px; box-shadow:var(--shadow-card);">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
          <div>
            <span style="font-weight:700; font-size:13px; color:var(--violet);">📐 MODEL B (Independent Quant)</span>
            <span style="font-size:11px; color:var(--text-muted); margin-left:6px;">Pure OHLC + GEX + Conformal</span>
          </div>
          ${getModelBadge(b.brier_score, b.resolved, b.total)}
        </div>
        <div style="display:grid; grid-template-columns: 1fr 1fr 1fr; gap:10px; text-align:center;">
          <div style="background:var(--bg-subtle); border:1px solid var(--border); padding:8px 6px; border-radius:6px;">
            <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Forward Bets</div>
            <div style="font-size:16px; font-weight:800; color:var(--text-main);">${b.total}</div>
          </div>
          <div style="background:var(--bg-subtle); border:1px solid var(--border); padding:8px 6px; border-radius:6px;">
            <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Matured</div>
            <div style="font-size:16px; font-weight:800; color:var(--violet);">${b.resolved}</div>
          </div>
          <div style="background:var(--bg-subtle); border:1px solid var(--border); padding:8px 6px; border-radius:6px;">
            <div style="font-size:11px; color:var(--text-muted); margin-bottom:2px;">Hit Rate</div>
            ${getHitRateDisplay(b.resolved, b.accuracy_pct)}
          </div>
        </div>
      </div>

      <!-- Explainer & Ledger Drawer -->
      <div style="grid-column: 1 / -1; background:var(--bg-subtle); border:1px dashed var(--border); border-radius:8px; padding:10px 14px; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:10px;">
        <div style="font-size:12px; color:var(--text-muted); line-height:1.5; flex:1; min-width:280px;">
          ℹ️ <strong>What is this?</strong> Both models generate falsifiable forward probability forecasts (e.g. 14d, 30d, 60d price targets or stop levels). Because holding horizons mature in the future, predictions remain <em>Pending</em> until their target dates expire.
        </div>
        <button class="btn secondary" onclick="AppSwing.toggleForecastsList()" id="btn-toggle-forecasts" style="padding:5px 12px; font-size:11.5px; white-space:nowrap;">
          ${wasOpen ? '✕ Close Forecasts Ledger' : `👁️ View Active Forecasts Ledger (${(data.recent_audits || []).length})`}
        </button>
      </div>

      <!-- Expandable Forecasts Drawer -->
      <div id="forecasts-ledger-drawer" style="grid-column: 1 / -1; display:${wasOpen ? 'block' : 'none'}; background:var(--bg-surface); border:1px solid var(--border); border-radius:8px; padding:14px; max-height:360px; overflow-y:auto; box-shadow:var(--shadow-card);">
        <div style="font-size:12px; font-weight:700; color:var(--text-main); margin-bottom:8px; display:flex; justify-content:space-between;">
          <span>📋 TRACKED PROBABILITY FORECASTS</span>
          <span style="font-size:11px; color:var(--text-muted);">Audited daily at market close</span>
        </div>
        <table style="width:100%; font-size:11.5px; border-collapse:collapse; text-align:left;">
          <thead>
            <tr style="border-bottom:1px solid var(--border); color:var(--text-muted);">
              <th style="padding:6px;">Ticker</th>
              <th style="padding:6px;">Model</th>
              <th style="padding:6px;">Horizon</th>
              <th style="padding:6px;">Target Date</th>
              <th style="padding:6px;">Event Forecast</th>
              <th style="padding:6px;">Probability</th>
              <th style="padding:6px;">Outcome</th>
            </tr>
          </thead>
          <tbody>
            ${(data.recent_audits || []).map(f => {
              const modelBadge = f.model_type.includes('PINE') 
                ? '<span class="pill cyan" style="font-size:10px;">Model A</span>' 
                : '<span class="pill purple" style="font-size:10px;">Model B</span>';
              let outcomeBadge = '<span class="pill muted" style="font-size:10px;">⏳ Pending</span>';
              if (f.actual_outcome === 1) outcomeBadge = '<span class="pill green" style="font-size:10px;">✅ Occurred</span>';
              else if (f.actual_outcome === 0) outcomeBadge = '<span class="pill red" style="font-size:10px;">❌ Not Met</span>';

              return `
                <tr style="border-bottom:1px solid rgba(255,255,255,0.04);">
                  <td style="padding:6px; font-weight:700; color:#38bdf8;">${f.ticker}</td>
                  <td style="padding:6px;">${modelBadge}</td>
                  <td style="padding:6px;">${f.horizon_days}d</td>
                  <td style="padding:6px; font-family:monospace;">${f.target_date}</td>
                  <td style="padding:6px; color:#e2e8f0; max-width:320px;">${f.event_description}</td>
                  <td style="padding:6px; font-weight:700; color:#fbbf24;">${Math.round(f.predicted_probability * 100)}%</td>
                  <td style="padding:6px;">${outcomeBadge}</td>
                </tr>
              `;
            }).join('')}
          </tbody>
        </table>
      </div>
    `;

    // Restore previous scroll position if drawer was previously open
    if (wasOpen) {
      const newDrawer = document.getElementById('forecasts-ledger-drawer');
      if (newDrawer && prevScrollTop > 0) {
        newDrawer.scrollTop = prevScrollTop;
      }
    }
  },

  toggleForecastsList() {
    const drawer = document.getElementById('forecasts-ledger-drawer');
    const btn = document.getElementById('btn-toggle-forecasts');
    if (!drawer) return;
    const isOpening = (drawer.style.display === 'none' || !drawer.style.display);
    this._isForecastsDrawerOpen = isOpening;
    if (isOpening) {
      drawer.style.display = 'block';
      if (btn) btn.innerText = '✕ Close Forecasts Ledger';
    } else {
      drawer.style.display = 'none';
      if (btn) {
        const count = (this._cachedCalibrationData?.recent_audits || []).length;
        btn.innerText = `👁️ View Active Forecasts Ledger (${count})`;
      }
    }
  },

  async triggerCalibrationAudit() {
    const pill = document.getElementById('calibration-status-pill');
    if (pill) pill.innerText = 'Auditing...';
    try {
      const res = await fetch('/api/superforecasting/audit', { method: 'POST' });
      const data = await res.json();
      if (pill) pill.innerText = `${data.indexed_count || 0} Indexed`;
      await this.loadCalibrationScoreboard();
    } catch (e) {
      alert('Audit trigger failed: ' + e.message);
      if (pill) pill.innerText = 'Audit Error';
    }
  }
};

// Immediate Self-Healing Auto-Load for Calibration Scoreboard & Schwab Screener
if (document.readyState === 'complete' || document.readyState === 'interactive') {
  setTimeout(() => {
    if (window.AppSwing) {
      window.AppSwing.loadCalibrationScoreboard();
      window.AppSwing.loadSchwabScreener();
      window.AppSwing.startContinuousScreenerPolling();
    }
  }, 50);
} else {
  document.addEventListener('DOMContentLoaded', () => {
    setTimeout(() => {
      if (window.AppSwing) {
        window.AppSwing.loadCalibrationScoreboard();
        window.AppSwing.loadSchwabScreener();
        window.AppSwing.startContinuousScreenerPolling();
      }
    }, 50);
  });
}

// Global Keyboard Shortcuts for In-App Research Modal & TV Chart Modal
document.addEventListener('keydown', (e) => {
  const isTyping = ['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName) || e.target.isContentEditable;
  const repModal = document.getElementById('report-modal');
  const isRepModalOpen = repModal && repModal.style.display !== 'none' && !repModal.classList.contains('minimized');

  if (e.key === 'Escape') {
    if (window.AppSwing && typeof window.AppSwing.closeTradingViewModal === 'function') {
      window.AppSwing.closeTradingViewModal();
    }
    if (isRepModalOpen && window.AppSwing && typeof window.AppSwing.closeReportModal === 'function') {
      window.AppSwing.closeReportModal();
    }
    const ofModal = document.getElementById('options-flow-modal');
    if (ofModal && ofModal.style.display !== 'none' && window.AppDesk && typeof window.AppDesk.closeOptionsFlowModal === 'function') {
      window.AppDesk.closeOptionsFlowModal();
    }
    return;
  }

  if (isRepModalOpen && !isTyping) {
    if (e.key === '[' || e.key === 'k' || e.key === 'K') {
      e.preventDefault();
      if (window.AppSwing && typeof window.AppSwing.prevCandidate === 'function') {
        window.AppSwing.prevCandidate();
      }
      return;
    }
    if (e.key === ']' || e.key === 'j' || e.key === 'J') {
      e.preventDefault();
      if (window.AppSwing && typeof window.AppSwing.nextCandidate === 'function') {
        window.AppSwing.nextCandidate();
      }
      return;
    }
    if (['1', '2', '3', '4', '5', '6', '7'].includes(e.key)) {
      e.preventDefault();
      const tabMap = { '1': 'dec', '2': 'arb', '3': 'plan', '4': 'chart', '5': 'flow', '6': 'trades', '7': 'history' };
      if (window.AppSwing && typeof window.AppSwing.switchDossierTab === 'function') {
        window.AppSwing.switchDossierTab(tabMap[e.key]);
      }
      return;
    }
  }
});


