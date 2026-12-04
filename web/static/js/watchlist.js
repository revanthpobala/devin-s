/**
 * Watchlist & Triggers Table Controller
 */
window.AppWatchlist = {
  _allTargets: [],
  _activeFilter: 'ACTIONABLE',
  _decisionFilter: 'ALL',
  _actionFilter: 'ALL',
  _auditData: null,
  _activeAuditTab: 'ALL',
  _auditSearchQuery: '',
  _searchQuery: '',
  _radarSearchQuery: '',
  _sortCol: 'date',
  _sortAsc: false,
  _viewMode: 'table', // 'table' | 'cards'
  _groupBy: 'none',   // 'none' | 'date' | 'ticker' | 'status'
  _pageSize: 25,      // 10 | 25 | 50 | 100 | 'all'
  _currentPage: 1,
  _collapsedGroups: new Set(),
  _isPolling: false,
  _activeOpenCharts: new Set(),
  _activeSnapshotToggles: new Set(),
  _activeTradeIdeasToggles: new Set(),
  _lastTargetsJson: '',

  toggleTradeIdeas(sym) {
    const s = (sym || '').toUpperCase().trim();
    if (!s) return;
    if (this._activeTradeIdeasToggles.has(s)) {
      this._activeTradeIdeasToggles.delete(s);
    } else {
      this._activeTradeIdeasToggles.add(s);
    }
    this.render();
    this.renderRadarWidget();
  },

  isActionableNow(t) {
    const a = t.action;
    if (!a) return false;
    const dist = Math.abs(Number(t.distance_to_entry_pct == null ? 99 : t.distance_to_entry_pct));
    return ['ACT', 'CHECK', 'EXIT', 'TAKE PROFIT', 'HOLD'].includes(a.label) || (a.label === 'SKIP' && dist === 0) || (a.label === 'WAIT' && dist <= 1.5);
  },

  agentLineHtml(t, small) {
    const ag = t && t.agent;
    if (!ag || !ag.stance) return '';
    const st = String(ag.stance || '').toUpperCase();
    const muted = st === 'PASS' || st === 'CANCELLED' || st === 'ERROR';
    const txt = st === 'OPEN'
      ? `took @ $${Number(ag.fill_px || 0).toFixed(2)}`
      : st === 'PENDING'
      ? `limit @ $${Number(ag.limit_px || t.entry_zone_high || 0).toFixed(2)}`
      : st === 'CLOSED'
      ? `closed ${(Number(ag.r_net || 0) >= 0 ? '+' : '')}${Number(ag.r_net || 0).toFixed(2)}R`
      : st === 'PASS'
      ? 'passed'
      : st.toLowerCase();
    const tip = String(ag.reason || '').replace(/"/g, '&quot;');
    return `<div style="margin-top:${small ? 2 : 3}px; font-size:10px; font-weight:700; color:${muted ? 'var(--text-muted)' : 'var(--cyan)'};" title="${tip}">🤖 Agent: ${txt}</div>`;
  },

  actionBadge(t, small) {
    const a = t.action;
    if (!a) return this.agentLineHtml(t, small) || null;
    const c = { green: '#10b981', yellow: '#facc15', orange: '#f97316', amber: '#f59e0b', cyan: '#06b6d4', red: '#f43f5e', muted: 'var(--text-muted)' }[a.tone] || 'var(--text-muted)';
    const unfav = t.horizon_1m_conflict
      ? ` <span class="pill" style="font-size:9px; padding:1px 6px; font-weight:900; color:#f59e0b; border:1px solid #f59e0b;" title="The writer's own 1M horizon reads UNFAVORABLE on this long swing entry. Non-blocking warning — measured cohort (VICR, ORCL, SWKS, ALNY) stopped out at -1R.">1M UNFAV</span>`
      : '';
    return `<span class="pill" style="font-size:${small ? 10 : 11}px; padding:2px 8px; font-weight:900; letter-spacing:0.4px; color:${c}; border:1px solid ${c};" title="${String(a.why || '').replace(/"/g, '&quot;')}">${a.label}</span>${unfav}` +
      (small ? '' : `<div style="margin-top:3px; font-size:10px; line-height:1.3; max-width:210px; white-space:normal; color:var(--text-muted);">${a.why || ''}</div>`) +
      this.agentLineHtml(t, small);
  },

  async loadWatchlist() {
    if (this._loadingWatchlist) return;
    this._loadingWatchlist = true;
    try {
      const data = await window.AppApi.getWatchTargets();
      if (!data || data.notModified) return;
      const newTargets = Array.isArray(data.targets) ? data.targets : [];
      try {
        const sg = await window.AppApi.getSuggestedTrades();
        const byId = new Map(((sg && sg.trades) || []).map((x) => [x.id, x]));
        newTargets.forEach((t) => {
          const x = byId.get(t.id);
          if (x) {
            t.action = x.action;
            t.rr_live = x.rr_live;
            if (x.distance_to_entry_pct != null) t.distance_to_entry_pct = x.distance_to_entry_pct;
            if (!t.last_price && x.last_price) t.last_price = x.last_price;
            if (!t.agent && x.agent) t.agent = x.agent;
          }
        });
      } catch (e) { /* rows fall back to their raw status */ }
      const newJson = JSON.stringify(newTargets);
      const isUnchanged = (newJson === this._lastTargetsJson);
      this._lastTargetsJson = newJson;
      this._allTargets = newTargets;
      this._perfData = data.performance || null;

      // Sync audit summary badge in toolbar (quietly)
      try { this.loadAuditSummaryOnly(); } catch (e) { }

      // If data has not changed at all, skip full DOM rebuilds entirely
      const wlContainer = document.getElementById('watchlist-content-container');
      const needsInitialPaint = wlContainer && String(wlContainer.textContent || '').includes('Loading watchlist');
      if (isUnchanged && !needsInitialPaint) return;

      // Always update full table tab if on watchlist desk
      try { this.render(); } catch (err1) { console.error('Error in render():', err1); }

      // If a user is actively viewing an open live chart in the radar widget, do NOT wipe the iframe!
      if (this._activeOpenCharts && this._activeOpenCharts.size > 0) {
        this._updateRadarCardPricesOnly();
        return;
      }

      try { this.renderRadarWidget(); } catch (err2) { console.error('Error in renderRadarWidget():', err2); }
    } catch (e) {
      console.error('Failed loading watchlist targets', e);
      if (!this._allTargets || this._allTargets.length === 0) {
        const radarEl = document.getElementById('swing-radar-widget');
        if (radarEl) {
          radarEl.innerHTML = `
            <div style="color:var(--text-muted); font-size:12px; text-align:center; padding:12px;">
              ⚠️ Unable to connect to watch database. Retrying...
            </div>
          `;
        }
      }
    } finally {
      this._loadingWatchlist = false;
    }
  },

  _updateRadarCardPricesOnly() {
    if (!this._allTargets) return;
    this._allTargets.forEach(t => {
      const sym = (t.ticker || '').toUpperCase();
      const spotEl = document.getElementById(`radar-spot-${sym}`);
      if (spotEl && t.last_price) {
        const spot = Number(t.last_price || 0);
        spotEl.textContent = spot > 0 ? `$${spot.toFixed(2)}` : '--.--';
      }
    });
  },

  _lastPricePollTime: null,

  async pollRealtimeSilently() {
    if (this._isPolling) return;
    this._isPolling = true;
    const radarPill = document.getElementById('radar-count-pill');
    if (radarPill) radarPill.innerText = '⚡ Refreshing Quotes...';

    try {
      const res = await window.AppApi.pollWatchTargets();
      this._lastPricePollTime = new Date();
      await this.loadWatchlist();
      this.updateLivePriceTimestamp();
    } catch (e) {
      console.warn('Silent live price poll failed:', e);
      if (radarPill) radarPill.innerText = 'Realtime Quotes';
    } finally {
      this._isPolling = false;
    }
  },

  updateLivePriceTimestamp() {
    const radarPill = document.getElementById('radar-count-pill');
    if (!radarPill) return;
    if (this._lastPricePollTime) {
      const timeStr = this._lastPricePollTime.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
      radarPill.innerHTML = `🟢 Live ${timeStr} <span style="font-size:10px; opacity:0.8;">(Auto 1m)</span>`;
      radarPill.className = 'pill green';
    }
  },

  async pollRealtimeNow() {
    if (this._isPolling) return;
    this._isPolling = true;
    const btn = document.getElementById('btn-poll-watchlist');
    if (btn) {
      btn.innerHTML = '🔄 Polling Realtime Quotes...';
      btn.disabled = true;
    }

    try {
      const res = await window.AppApi.pollWatchTargets();
      this._lastPricePollTime = new Date();
      if (res && res.updated_count !== undefined) {
        if (window.AppStatus) {
          window.AppStatus.showToast(`✅ Polled and updated ${res.updated_count} targets in realtime!`);
        }
      }
      await this.loadWatchlist();
      this.updateLivePriceTimestamp();
    } catch (e) {
      alert(`Polling error: ${e.message}`);
    } finally {
      this._isPolling = false;
      if (btn) {
        btn.innerHTML = '🔄 Poll Realtime Prices';
        btn.disabled = false;
      }
    }
  },

  _syncStatusTabs() {
    document.querySelectorAll('.tab-pill-btn[data-tab]').forEach(b => {
      b.classList.toggle('active', !this._searchQuery && b.dataset.tab === this._activeFilter);
    });
  },

  _clearSearchBox(id) {
    const inp = document.getElementById(id);
    if (inp && inp.value) inp.value = '';
  },

  _matchesSearch(t, query) {
    const q = String(query || '').trim().toLowerCase();
    if (!q) return true;
    const flat = v => Array.isArray(v) ? v.join(' ') : (v == null ? '' : String(v));
    const comp = (window.AppUtils && window.AppUtils.getCompanyName) ? window.AppUtils.getCompanyName(t.ticker) : '';
    const pj = t.parsed_json || {};
    const act = t.action || {};
    const hay = [
      t.ticker, comp, t.date, t.research_timestamp, t.status, t.side,
      t.verdict, pj.judge_verdict, t.decision_label, t.decision_code, t.decision_why,
      act.label, act.why, t.setup_lane, t.trade_label, t.options_summary, t.options_structure,
      t.entry_zone_low, t.entry_zone_high, t.breakout_level, t.tactical_stop, t.target_1, t.target_2, t.last_price,
      t.thesis, pj.thesis, t.notes
    ].map(flat).join(' ').toLowerCase();
    return q.split(/\s+/).every(tok => {
      const clean = tok.replace(/^\$/, '');
      return !clean || hay.includes(clean);
    });
  },

  setFilterTab(tab) {
    this._activeFilter = tab || 'ALL';
    this._decisionFilter = 'ALL';
    this._actionFilter = 'ALL';
    this._searchQuery = '';
    this._clearSearchBox('watchlist-search-input');
    this._currentPage = 1;
    this.render();
  },

  setSearchQuery(query) {
    this._searchQuery = (query || '').trim().toLowerCase();
    this._currentPage = 1;
    this.render();
  },

  setDecisionFilter(key) {
    this._decisionFilter = key || 'ALL';
    this._activeFilter = 'ALL';
    this._actionFilter = 'ALL';
    this._searchQuery = '';
    this._clearSearchBox('watchlist-search-input');
    this._currentPage = 1;
    this.render();
  },

  updateDecisionChips() {
    const el = document.getElementById('watchlist-decision-chips');
    if (!el) return;
    const all = this._allTargets || [];
    const defs = [
      ['ALL', 'All'], ['ENTER', 'ENTER'], ['ARMED', 'ARMED'], ['STALK', 'STALK'],
      ['WATCH', 'WATCH'], ['HOLD', 'HOLD'], ['TRIM', 'TRIM'], ['SKIP', 'SKIP'], ['OTHER', 'OTHER']
    ];
    const counts = { ALL: all.length };
    all.forEach(t => {
      const k = this._radarDecisionKey(t);
      counts[k] = (counts[k] || 0) + 1;
    });
    el.innerHTML = defs
      .filter(([k]) => k === 'ALL' || counts[k] > 0)
      .map(([k, label]) => {
        const active = !this._searchQuery && (k === 'ALL'
          ? this._activeFilter === 'ALL' && (this._decisionFilter || 'ALL') === 'ALL'
          : (this._decisionFilter || 'ALL') === k);
        return `<button class="tab-pill-btn ${active ? 'active' : ''}" onclick="AppWatchlist.setDecisionFilter('${k}')">${label} (${counts[k] || 0})</button>`;
      }).join('');
  },

  _actionKey(t) {
    const v = String(t.decision_label || '').toUpperCase().trim();
    if (!v) return 'NONE';
    if (v.startsWith('BUY ON PULLBACK')) return 'BUY_ON_PULLBACK';
    if (v.startsWith('BUY NOW')) return 'BUY_NOW';
    if (v.startsWith('WAIT')) return 'WAIT';
    if (v.startsWith('AVOID')) return 'AVOID';
    if (v.startsWith('HOLD')) return 'HOLD';
    if (v.startsWith('TRIM')) return 'TRIM';
    if (v.startsWith('SELL ON RALLY')) return 'SELL_ON_RALLY';
    if (v.startsWith('SELL NOW')) return 'SELL_NOW';
    if (v.startsWith('SELL')) return 'SELL';
    if (v.startsWith('EXIT')) return 'EXIT';
    return 'OTHER';
  },

  setActionFilter(key) {
    this._actionFilter = key || 'ALL';
    this._activeFilter = 'ALL';
    this._decisionFilter = 'ALL';
    this._searchQuery = '';
    this._clearSearchBox('watchlist-search-input');
    this._currentPage = 1;
    this.render();
  },

  updateActionChips() {
    const el = document.getElementById('watchlist-action-chips');
    if (!el) return;
    const all = this._allTargets || [];
    const defs = [
      ['ALL', 'All'], ['BUY_ON_PULLBACK', 'BUY ON PULLBACK'], ['BUY_NOW', 'BUY NOW'],
      ['WAIT', 'WAIT'], ['AVOID', 'AVOID'], ['HOLD', 'HOLD'], ['TRIM', 'TRIM'],
      ['SELL_ON_RALLY', 'SELL ON RALLY'], ['SELL_NOW', 'SELL NOW'], ['NONE', 'NO REPORT'], ['OTHER', 'OTHER']
    ];
    const counts = { ALL: all.length };
    all.forEach(t => {
      const k = this._actionKey(t);
      counts[k] = (counts[k] || 0) + 1;
    });
    el.innerHTML = defs
      .filter(([k]) => k === 'ALL' || counts[k] > 0)
      .map(([k, label]) => {
        const active = !this._searchQuery && (k === 'ALL'
          ? this._activeFilter === 'ALL' && (this._actionFilter || 'ALL') === 'ALL'
          : (this._actionFilter || 'ALL') === k);
        return `<button class="tab-pill-btn ${active ? 'active' : ''}" onclick="AppWatchlist.setActionFilter('${k}')">${label} (${counts[k] || 0})</button>`;
      }).join('');
  },

  setSort(col) {
    if (this._sortCol === col) {
      this._sortAsc = !this._sortAsc;
    } else {
      this._sortCol = col;
      this._sortAsc = true;
    }
    this._currentPage = 1;
    this.render();
  },

  setViewMode(mode) {
    this._viewMode = mode;
    const btnTbl = document.getElementById('view-btn-table');
    const btnCards = document.getElementById('view-btn-cards');
    if (btnTbl) btnTbl.classList.toggle('active', mode === 'table');
    if (btnCards) btnCards.classList.toggle('active', mode === 'cards');
    this.render();
  },

  setGroupBy(mode) {
    this._groupBy = mode || 'none';
    ['none', 'date', 'ticker', 'status'].forEach(m => {
      const btn = document.getElementById(`grp-btn-${m}`);
      if (btn) btn.classList.toggle('active', m === this._groupBy);
    });

    const toggleBtn = document.getElementById('btn-toggle-all-groups');
    if (toggleBtn) {
      toggleBtn.style.display = (this._groupBy === 'none') ? 'none' : 'inline-flex';
      toggleBtn.innerHTML = '▼ Collapse All';
    }

    this._collapsedGroups.clear();
    this._currentPage = 1;
    this.render();
  },

  setPageSize(size) {
    this._pageSize = (size === 'all') ? 'all' : (parseInt(size, 10) || 10);
    this._currentPage = 1;
    const select = document.getElementById('select-watchlist-pagesize');
    if (select && select.value !== String(size)) {
      select.value = String(size);
    }
    this.render();
  },

  setPage(page) {
    this._currentPage = page;
    this.render();
    const c = document.getElementById('watchlist-content-container');
    if (c) c.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  },

  toggleGroup(groupId) {
    if (this._collapsedGroups.has(groupId)) {
      this._collapsedGroups.delete(groupId);
    } else {
      this._collapsedGroups.add(groupId);
    }
    this.render();
  },

  toggleAllGroups() {
    const groupIds = this._getCurrentGroupIds();
    const btn = document.getElementById('btn-toggle-all-groups');
    const allCollapsed = groupIds.length > 0 && groupIds.every(id => this._collapsedGroups.has(id));
    if (allCollapsed) {
      this._collapsedGroups.clear();
      if (btn) btn.innerHTML = '▼ Collapse All';
    } else {
      groupIds.forEach(id => this._collapsedGroups.add(id));
      if (btn) btn.innerHTML = '▶ Expand All';
    }
    this.render();
  },

  _getCurrentGroupIds() {
    const targets = this.getFilteredTargets();
    const ids = [];
    if (this._groupBy === 'date') {
      const seen = new Set();
      targets.forEach(t => {
        const dt = t.date || 'Undated';
        if (!seen.has(dt)) { seen.add(dt); ids.push(`date-${dt}`); }
      });
    } else if (this._groupBy === 'ticker') {
      const seen = new Set();
      targets.forEach(t => {
        const sym = (t.ticker || '').toUpperCase();
        if (sym && !seen.has(sym)) { seen.add(sym); ids.push(`ticker-${sym}`); }
      });
    } else if (this._groupBy === 'status') {
      const seen = new Set();
      targets.forEach(t => {
        const st = (t.status || 'STALKING').toUpperCase();
        if (!seen.has(st)) { seen.add(st); ids.push(`status-${st}`); }
      });
    }
    return ids;
  },

  isReversalSetup(t) {
    if (!t) return false;
    const al = t.action_long || (t.parsed_json && t.parsed_json.action_long);
    const isCode20 = al === 20 || al === '20' || al === 'REVERSAL BUY';
    const extZ = t.ext_z !== undefined && t.ext_z !== null ? Number(t.ext_z) : (t.parsed_json && t.parsed_json.ext_z !== undefined ? Number(t.parsed_json.ext_z) : null);
    const isExtZ = extZ !== null && extZ <= -1.5;
    const lane = (t.setup_lane || (t.parsed_json && t.parsed_json.setup_lane) || '').toUpperCase();
    const isOversoldLane = lane.includes('OVERSOLD') || lane.includes('REVERSAL') || lane.includes('BOTTOM_FISH');
    const isRevVerdict = (t.verdict || (t.parsed_json && t.parsed_json.judge_verdict) || '').toUpperCase().includes('REVERSAL');
    const rz = t.rev_zone_long !== undefined && t.rev_zone_long !== null ? Number(t.rev_zone_long) : (t.parsed_json && t.parsed_json.rev_zone_long !== undefined ? Number(t.parsed_json.rev_zone_long) : null);
    const isRevZone = rz !== null && rz >= 4.0;

    // Check thesis or notes for capitulation / oversold / bottoming keywords
    const thesis = Array.isArray(t.thesis) ? t.thesis.join(' ') : (t.parsed_json && Array.isArray(t.parsed_json.thesis) ? t.parsed_json.thesis.join(' ') : String(t.thesis || ''));
    const notes = String(t.notes || '');
    const isCapitulation = (thesis + ' ' + notes).toLowerCase().includes('capitulation') ||
      (thesis + ' ' + notes).toLowerCase().includes('v-bottom') ||
      (thesis + ' ' + notes).toLowerCase().includes('oversold');

    return isCode20 || isExtZ || isOversoldLane || isRevVerdict || isRevZone || isCapitulation;
  },

  isPaperTradeRow(t) {
    if (!t) return false;
    if (t.is_paper_trade !== undefined) return Boolean(t.is_paper_trade);
    return (t.status || '').toUpperCase() === 'IN_TRADE' && !t.is_manage_holding;
  },

  isBrokerOrTakenRow(t) {
    if (!t) return false;
    return Boolean(t.is_taken || t.user_taken || t.taken || t.broker_held);
  },

  getFilteredTargets() {
    let list = this._allTargets || [];

    if (this._searchQuery) {
      // 2. Search Query
      list = list.filter(t => this._matchesSearch(t, this._searchQuery));
    } else {
      // 1. Status Filter Tab
      if (this._activeFilter === 'MY_TRADES') {
        list = list.filter(t => this.isBrokerOrTakenRow(t));
      } else if (this._activeFilter === 'ACTIONABLE') {
        list = list.filter(t => {
          if (t.action) return this.isActionableNow(t);
          const st = (t.status || '').toUpperCase();
          return st === 'IN_ZONE' || st === 'IN_TRADE';
        });
      } else if (this._activeFilter === 'RESEARCHED') {
        list = list.filter(t => (t.status || '').toUpperCase() !== 'UNRESEARCHED');
      } else if (this._activeFilter === 'REVERSALS') {
        list = list.filter(t => this.isReversalSetup(t));
      } else if (this._activeFilter === 'UNRESEARCHED') {
        list = list.filter(t => (t.status || '').toUpperCase() === 'UNRESEARCHED');
      } else if (this._activeFilter === 'IN_TRADE' || this._activeFilter === 'PAPER_TRADES') {
        list = list.filter(t => this.isPaperTradeRow(t));
      } else if (this._activeFilter === 'TARGET_HIT') {
        list = list.filter(t => ['TARGET_HIT', 'COMPLETED'].includes((t.status || '').toUpperCase()));
      } else if (this._activeFilter === 'INVALIDATED') {
        list = list.filter(t => ['INVALIDATED', 'STOP_BREACHED', 'STOPPED'].includes((t.status || '').toUpperCase()));
      } else if (this._activeFilter !== 'ALL') {
        list = list.filter(t => (t.status || '').toUpperCase() === this._activeFilter);
      }

      // 1b. Decision-summary filter
      if (this._decisionFilter && this._decisionFilter !== 'ALL') {
        list = list.filter(t => this._radarDecisionKey(t) === this._decisionFilter);
      }

      // 1c. Action-label filter (BUY ON PULLBACK / BUY NOW / WAIT / AVOID / ...)
      if (this._actionFilter && this._actionFilter !== 'ALL') {
        list = list.filter(t => this._actionKey(t) === this._actionFilter);
      }
    }

    // 3. Sorting
    list = [...list].sort((a, b) => {
      if (this._activeFilter === 'IN_TRADE' || this._activeFilter === 'PAPER_TRADES') {
        const openA = a.is_paper_open ? 1 : 0;
        const openB = b.is_paper_open ? 1 : 0;
        if (openA !== openB) return openB - openA;
      }
      // Priority handling for research timestamp / date:
      // Researched items always sort above UNRESEARCHED items unless explicitly inverted
      if (this._sortCol === 'date' || this._sortCol === 'research_timestamp') {
        const isResearchedA = a.status !== 'UNRESEARCHED' && a.research_timestamp && !String(a.research_timestamp).startsWith('1970');
        const isResearchedB = b.status !== 'UNRESEARCHED' && b.research_timestamp && !String(b.research_timestamp).startsWith('1970');

        if (!this._sortAsc) {
          // Newest first: researched on top, sorted newest to oldest
          if (isResearchedA && !isResearchedB) return -1;
          if (!isResearchedA && isResearchedB) return 1;
        } else {
          // Oldest first
          if (!isResearchedA && isResearchedB) return -1;
          if (isResearchedA && !isResearchedB) return 1;
        }

        const timeA = a.research_timestamp || a.updated_at || a.date || '';
        const timeB = b.research_timestamp || b.updated_at || b.date || '';
        return this._sortAsc ? timeA.localeCompare(timeB) : timeB.localeCompare(timeA);
      }

      let valA = a[this._sortCol];
      let valB = b[this._sortCol];

      const nullA = valA === null || valA === undefined || valA === '';
      const nullB = valB === null || valB === undefined || valB === '';
      if (nullA && nullB) return 0;
      if (nullA) return 1;
      if (nullB) return -1;

      if (typeof valA === 'string' || typeof valB === 'string') {
        return this._sortAsc ? String(valA).localeCompare(String(valB)) : String(valB).localeCompare(String(valA));
      }
      return this._sortAsc ? Number(valA) - Number(valB) : Number(valB) - Number(valA);
    });

    return list;
  },

  updateFilterCounts() {
    const all = this._allTargets || [];
    const countAll = all.length;
    const countActionable = all.filter(t => t.action ? this.isActionableNow(t) : ['IN_ZONE', 'IN_TRADE'].includes((t.status || '').toUpperCase())).length;
    const countResearched = all.filter(t => (t.status || '').toUpperCase() !== 'UNRESEARCHED').length;
    const countReversals = all.filter(t => this.isReversalSetup(t)).length;
    const countUnresearched = all.filter(t => (t.status || '').toUpperCase() === 'UNRESEARCHED').length;
    const countInZone = all.filter(t => (t.status || '').toUpperCase() === 'IN_ZONE').length;
    const countStalking = all.filter(t => (t.status || '').toUpperCase() === 'STALKING').length;
    const countInTrade = all.filter(t => this.isPaperTradeRow(t)).length;
    const countPaperOpen = all.filter(t => Boolean(t.is_paper_open || ((t.status || '').toUpperCase() === 'IN_TRADE' && !t.is_manage_holding))).length;
    const countTargetHit = all.filter(t => ['TARGET_HIT', 'COMPLETED'].includes((t.status || '').toUpperCase())).length;
    const countInvalid = all.filter(t => ['INVALIDATED', 'STOP_BREACHED', 'STOPPED'].includes((t.status || '').toUpperCase())).length;
    const countMyTrades = all.filter(t => this.isBrokerOrTakenRow(t)).length;

    const setBadge = (id, count) => {
      const el = document.getElementById(id);
      if (el) el.innerText = count;
    };

    setBadge('count-tab-all', countAll);
    setBadge('count-tab-my-trades', countMyTrades);
    setBadge('count-tab-actionable', countActionable);
    setBadge('count-tab-researched', countResearched);
    setBadge('count-tab-reversals', countReversals);
    setBadge('count-tab-unresearched', countUnresearched);
    setBadge('count-tab-in-zone', countInZone);
    setBadge('count-tab-stalking', countStalking);
    setBadge('count-tab-in-trade', countInTrade);
    setBadge('count-tab-target-hit', countTargetHit);
    setBadge('count-tab-invalidated', countInvalid);
    setBadge('rf-count-intrade', countInTrade);
    setBadge('rf-count-my-trades', countMyTrades);
    setBadge('rf-count-researched', countResearched);

    const mainCount = document.getElementById('watchlist-total-count');
    if (mainCount) {
      mainCount.innerText = `${countAll} Targets`;
    }

    this.renderPerformanceStrip(all);

    const filtered = this.getFilteredTargets();
    const subBadge = document.getElementById('watchlist-pagination-badge');
    if (subBadge) {
      if (filtered.length === 0) {
        subBadge.innerText = '0 Targets';
      } else if (this._groupBy === 'none') {
        if (this._pageSize === 'all' || filtered.length <= this._pageSize) {
          subBadge.innerText = `Showing ${filtered.length} Targets`;
        } else {
          const startIdx = (this._currentPage - 1) * this._pageSize + 1;
          const endIdx = Math.min(this._currentPage * this._pageSize, filtered.length);
          subBadge.innerText = `Showing ${startIdx}–${endIdx} of ${filtered.length}`;
        }
      } else if (this._groupBy === 'date') {
        const uniqueDates = new Set(filtered.map(t => t.date || 'Undated')).size;
        subBadge.innerText = `${filtered.length} Targets in ${uniqueDates} Dates`;
      } else if (this._groupBy === 'ticker') {
        const uniqueTickers = new Set(filtered.map(t => (t.ticker || '').toUpperCase())).size;
        subBadge.innerText = `${filtered.length} Targets in ${uniqueTickers} Tickers`;
      } else if (this._groupBy === 'status') {
        const uniqueStatuses = new Set(filtered.map(t => (t.status || 'STALKING').toUpperCase())).size;
        subBadge.innerText = `${filtered.length} Targets in ${uniqueStatuses} Categories`;
      }
    }
  },

  renderPerformanceStrip(all) {
    const strip = document.getElementById('watchlist-performance-strip');
    if (!strip) return;

    let wonDollars = 0;
    let lostDollars = 0;
    let activeDollars = 0;
    let wonCount = 0;
    let lostCount = 0;
    let actCount = 0;

    all.forEach(t => {
      const st = (t.status || 'STALKING').toUpperCase();
      const isTerminated = ['TARGET_HIT', 'COMPLETED', 'INVALIDATED', 'STOP_BREACHED', 'STOPPED', 'MISSED_RUNAWAY', 'EXPIRED', 'REJECTED_BY_GATE', 'UNRESEARCHED'].includes(st);
      const evalVerdict = (t.evaluation_verdict || '').toUpperCase();
      const isVetoed = ['STAND_ASIDE', 'TARGET_HIT', 'STOP_BREACHED'].includes(evalVerdict);
      const spot = Number(t.last_price || t.spot_price || 0);
      const dist = t.distance_to_entry_pct;
      const isNear = spot > 0 && dist !== null && dist !== undefined && Math.abs(dist) <= 1.0;
      if (!isTerminated && !isVetoed && (Boolean(t.is_actionable_now || t.is_actionable) || st === 'IN_ZONE' || st === 'IN_TRADE' || isNear || Boolean(t.options_actionable))) {
        actCount++;
      }

      const isFilled = Boolean(t.paper_fill || (!t.broker_held && t.fill_price) || t.was_filled || t.user_taken || t.is_paper_trade);
      const hasR = t.r_multiple !== undefined && t.r_multiple !== null;
      const rVal = hasR ? Number(t.r_multiple) : 0;

      if (st === 'TARGET_HIT' || st === 'COMPLETED') {
        if (hasR) {
          wonCount++;
          wonDollars += rVal;
        }
      } else if (st === 'STOP_BREACHED' || st === 'STOPPED' || (st === 'INVALIDATED' && isFilled)) {
        if (hasR) {
          lostCount++;
          lostDollars += rVal;
        }
      } else if (st === 'IN_TRADE' || st === 'IN_ZONE') {
        if (hasR) {
          activeDollars += rVal;
        }
      }
    });

    const audSum = (this._auditData && this._auditData.summary && Number(this._auditData.summary.resolved_count || 0) > 0)
      ? this._auditData.summary
      : null;
    if (audSum) {
      wonCount = Number(audSum.won_count || 0);
      lostCount = Number(audSum.lost_count || 0);
      wonDollars = Number(audSum.total_won || 0);
      lostDollars = Number(audSum.total_lost || 0);
      activeDollars = Number(audSum.total_floating || 0);
    }

    const totalResolved = wonCount + lostCount;
    const winRate = totalResolved > 0 ? ((wonCount / totalResolved) * 100).toFixed(1) : '0.0';
    const avgWin$ = wonCount > 0 ? (wonDollars / wonCount).toFixed(2) : 'n/a';
    const avgLoss$ = lostCount > 0 ? (lostDollars / lostCount).toFixed(2) : 'n/a';
    const netDollars = (wonDollars + lostDollars + activeDollars).toFixed(2);
    const netSign = Number(netDollars) >= 0 ? '+' : '-';
    const netColor = Number(netDollars) >= 0 ? 'var(--emerald-light, #10b981)' : 'var(--rose-light, #f43f5e)';
    const profitFactor = Math.abs(lostDollars) > 0 ? (Math.abs(wonDollars) / Math.abs(lostDollars)).toFixed(2) : 'n/a';

    strip.innerHTML = `
      <div class="perf-kpi-card win-rate" style="cursor:pointer;" onclick="AppWatchlist.setFilterTab('TARGET_HIT')" title="Click to view all winning trades">
        <span class="perf-kpi-title" title="Modelled from plan levels, not your fills. Under 200 resolved plans this is not a verdict; the measured lane wins about a third of the time and earns it on payoff.">🏆 Modelled Win Rate</span>
        <div class="perf-kpi-val" style="color:#10b981;">
          ${winRate}%
          <span class="perf-kpi-sub">(${wonCount} Won / ${lostCount} Stopped${totalResolved < 200 ? ", n<200: not a verdict" : ""})</span>
        </div>
      </div>

      <div class="perf-kpi-card avg-win">
        <span class="perf-kpi-title">📈 Avg Win (Suggested Trades)</span>
        <div class="perf-kpi-val" style="color:#34d399;">
          +${Number(avgWin$).toFixed(2)}R
          <span class="perf-kpi-sub">${wonCount} Spreads Hit</span>
        </div>
      </div>

      <div class="perf-kpi-card avg-loss" style="cursor:pointer;" onclick="AppWatchlist.setFilterTab('INVALIDATED')" title="Click to view all stopped trades">
        <span class="perf-kpi-title">📉 Avg Loss (Defined Risk)</span>
        <div class="perf-kpi-val" style="color:#f87171;">
          -${Math.abs(Number(avgLoss$)).toFixed(2)}R
          <span class="perf-kpi-sub">${lostCount} Stopped</span>
        </div>
      </div>

      <div class="perf-kpi-card net-alpha">
        <span class="perf-kpi-title">💰 Net Profit (Suggested Trades)</span>
        <div class="perf-kpi-val" style="color:${netColor};">
          ${netSign}${Math.abs(Number(netDollars)).toFixed(2)}R
          <span class="perf-kpi-sub">(${profitFactor} Profit Factor)</span>
        </div>
      </div>

      <div class="perf-kpi-card actionable" style="cursor:pointer;" onclick="AppWatchlist.setFilterTab('ACTIONABLE')" title="Click to filter to immediately Actionable Now setups">
        <span class="perf-kpi-title">⚡ Actionable Now</span>
        <div class="perf-kpi-val" style="color:#f59e0b;">
          ${actCount} Setups
          <span class="perf-kpi-sub">In Zone / In Trade</span>
        </div>
      </div>
    `;
  },

  render() {
    this._syncStatusTabs();
    this.updateFilterCounts();
    this.updateDecisionChips();
    this.updateActionChips();
    const container = document.getElementById('watchlist-content-container');
    if (!container) return;

    const targets = this.getFilteredTargets();

    if (targets.length === 0) {
      if (this._activeFilter === 'REVERSALS') {
        container.innerHTML = `
          <div style="text-align:center; padding:40px; color:var(--text-muted); font-size:13px;">
            <div style="font-size:16px; font-weight:600; margin-bottom:8px; color:var(--text);">No V-Bottom / Reversal Watch Targets Found</div>
            <div style="max-width:520px; margin:0 auto 16px auto; line-height:1.5;">
              None of the currently saved active watch targets meet the oversold / capitulation reversal criteria.
              You can scan the entire Schwab 1000 constituent universe for fresh V-bottom setups on the Screener desk, or view all saved targets.
            </div>
            <button onclick="AppWatchlist.setFilterTab('ALL')" class="btn-subtle" style="padding:6px 14px; font-size:12px; cursor:pointer; margin-right:8px;">Show All Targets</button>
            <a href="/alerts" class="btn-subtle" style="padding:6px 14px; font-size:12px; text-decoration:none; display:inline-block;">Open Schwab Screener ↗</a>
          </div>
        `;
      } else {
        container.innerHTML = `
          <div style="text-align:center; padding:40px; color:var(--text-muted); font-size:13px;">
            No targets found matching the current filter criteria.
          </div>
        `;
      }
      return;
    }

    if (this._viewMode === 'table') {
      this.renderTable(container, targets);
    } else {
      this.renderCards(container, targets);
    }
  },

  renderTableHeader() {
    const sortIndicator = (col) => {
      if (this._sortCol !== col) return '<span style="opacity:0.3; font-size:10px;"> ⇅</span>';
      return this._sortAsc ? ' ▲' : ' ▼';
    };

    return `
      <thead>
        <tr>
          <th onclick="AppWatchlist.setSort('ticker')">TICKER ${sortIndicator('ticker')}</th>
          <th onclick="AppWatchlist.setSort('date')">DATE / RESEARCH TIME ${sortIndicator('date')}</th>
          <th onclick="AppWatchlist.setSort('last_price')">LIVE SPOT ${sortIndicator('last_price')}</th>
          <th onclick="AppWatchlist.setSort('r_multiple')">SUGGESTED TRADE / R-MULTIPLE ${sortIndicator('r_multiple')}</th>
          <th>ENTRY ZONE</th>
          <th onclick="AppWatchlist.setSort('distance_to_entry_pct')">DIST % ${sortIndicator('distance_to_entry_pct')}</th>
          <th onclick="AppWatchlist.setSort('tactical_stop')">TACTICAL STOP ${sortIndicator('tactical_stop')}</th>
          <th>TARGET 1 / 2</th>
          <th onclick="AppWatchlist.setSort('status')">STATUS ${sortIndicator('status')}</th>
          <th>VERDICT / LANE</th>
          <th>ACTION</th>
          <th>OPTIONS STRUCTURE</th>
          <th>ACTIONS</th>
        </tr>
      </thead>
    `;
  },

  renderTargetRow(t) {
    const sym = (t.ticker || '').toUpperCase();
    const statusUpper = (t.status || 'STALKING').toUpperCase();
    const spot = Number(t.last_price || 0);

    // Fast rendering branch for Schwab 1000 unresearched constituents
    if (statusUpper === 'UNRESEARCHED') {
      const compW = window.AppUtils ? AppUtils.getCompanyName(sym) : sym;
      const compTitle = (compW || sym).replace(/"/g, '&quot;');
      const cleanDesc = (t.options_summary || 'Schwab 1000 Constituent').replace('Schwab 1000 (', '').replace(')', '');

      return `
        <tr style="opacity:0.85;">
          <td>
            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
              <span class="ticker-cell-sym" onclick="AppSwing.openReportModal(null, '${sym}')" style="cursor:pointer; color:var(--text-main); font-weight:800;" title="${compTitle} ($${sym}) - Click to view Dossier & Tactical Plan" data-ticker="${sym}">${sym}</span>
              <a href="/research/${sym}" target="_blank" onclick="event.stopPropagation()" style="text-decoration:none; font-size:11px; color:var(--text-muted); opacity:0.8; margin-left:-2px;" title="Open direct URL /research/${sym} in new tab">🔗</a>
              <span class="pill" style="font-size:9px; padding:1px 5px; opacity:0.75;">Constituent</span>
              <button class="btn secondary" onclick="AppSwing.openTradingViewModal('${sym}', 'D')" style="padding:2px 6px; font-size:10px; font-family:var(--font-mono); font-weight:700; background:var(--bg-subtle); border:1px solid var(--border); color:var(--text-main); cursor:pointer; border-radius:2px;" title="Open Real-Time Interactive TradingView Chart">
                📈 Chart
              </button>
            </div>
          </td>
          <td>
            <span style="font-size:10px; color:var(--text-muted); font-family:var(--font-mono);">Unresearched</span>
          </td>
          <td>
            <span style="font-family:'JetBrains Mono',monospace; font-weight:700; color:var(--text-muted); font-size:12.5px;">
              ${spot > 0 ? `$${spot.toFixed(2)}` : '--'}
            </span>
          </td>
          <td>
            <span style="color:var(--text-muted); font-size:11px;">--</span>
          </td>
          <td>
            <span style="color:var(--text-muted); font-size:11px;">--</span>
          </td>
          <td>
            <span style="color:var(--text-muted); font-size:11px;">--</span>
          </td>
          <td>
            <span style="color:var(--text-muted); font-size:11px;">--</span>
          </td>
          <td>
            <span style="color:var(--text-muted); font-size:11px;">--</span>
          </td>
          <td>
            <span class="pill" style="background:rgba(148,163,184,0.12); border:1px solid rgba(148,163,184,0.3); color:var(--text-muted); font-size:10px; font-weight:700;">⏳ UNRESEARCHED</span>
          </td>
          <td>
            <span style="color:var(--text-muted); font-size:11px;">--</span>
          </td>
          <td>
            <span style="color:var(--text-muted); font-size:11px;">--</span>
          </td>
          <td style="max-width:260px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${cleanDesc}">
            <span style="font-size:11px; color:var(--text-muted); font-style:italic;">${cleanDesc}</span>
          </td>
          <td>
            <div style="display:flex; align-items:center; gap:5px;">
              <button class="btn" onclick="AppSwing.triggerDeepResearch('${sym}')" style="padding:2px 8px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; background:rgba(6,182,212,0.15); border:1px solid rgba(6,182,212,0.45); color:var(--cyan-glow); cursor:pointer; border-radius:2px;" title="Queue Autonomous Deep Research for ${sym}">
                🚀 Research
              </button>
              <button class="btn secondary" onclick="AppWatchlist.deleteTarget('${sym}', '')" style="padding:2px 6px; font-size:10.5px; border-radius:2px; background:rgba(244,63,94,0.1); border:1px solid rgba(244,63,94,0.35); color:var(--rose-light);" title="Untrack ${sym}">
                🗑️
              </button>
            </div>
          </td>
        </tr>
      `;
    }
    const stop = Number(t.tactical_stop || 0);
    const entryLow = Number(t.entry_zone_low || 0);
    const entryHigh = Number(t.entry_zone_high || 0);
    const entryMid = Number(t.entry_midpoint || ((entryLow + entryHigh) / 2) || spot);
    const t1 = Number(t.target_1 || 0);
    const t2 = Number(t.target_2 || 0);

    const isIdeasOpen = Boolean(this._activeTradeIdeasToggles && this._activeTradeIdeasToggles.has(sym));
    const isOpenPos = this.isBrokerOrTakenRow(t);
    const posQtyRaw = Number(t.broker_qty || t.quantity || 100);
    const posQty = Number.isInteger(posQtyRaw) ? posQtyRaw : Number(posQtyRaw.toFixed(2));
    const posAvg = Number(t.broker_avg_price || t.fill_price || t.entry_price || spot);

    const dist = t.distance_to_entry_pct;
    let distBadgeClass = 'far';
    let distText = 'N/A';
    if (dist !== null && dist !== undefined) {
      const absDist = Math.abs(dist);
      if (absDist <= 1.0) distBadgeClass = 'near';
      else if (absDist <= 3.0) distBadgeClass = 'moderate';
      else distBadgeClass = 'far';
      distText = `${dist >= 0 ? '+' : ''}${Number(dist).toFixed(2)}%`;
    }
    if ((t.status || '').toUpperCase() === 'INVALIDATED' || (t.status || '').toUpperCase() === 'STOP_BREACHED') {
      distBadgeClass = 'invalid';
    }

    let statusBadgeClass = 'stalking';
    let statusIcon = '⏳';
    if (statusUpper === 'IN_ZONE') { statusBadgeClass = 'in_zone'; statusIcon = '🎯'; }
    else if (statusUpper === 'IN_TRADE') { statusBadgeClass = 'in_trade'; statusIcon = '🎯'; }
    else if (statusUpper === 'TESTING_SUPPORT') { statusBadgeClass = 'testing_support'; statusIcon = '⚠️'; }
    else if (t.reclaimed) { statusBadgeClass = 'reclaimed'; statusIcon = '📈'; }
    else if (statusUpper === 'INVALIDATED' || statusUpper === 'STOP_BREACHED') { statusBadgeClass = 'invalidated'; statusIcon = '🛑'; }
    else if (statusUpper === 'TARGET_HIT' || statusUpper === 'COMPLETED') { statusBadgeClass = 'target_hit'; statusIcon = '🏁'; }
    else if (statusUpper === 'MISSED_RUNAWAY') { statusBadgeClass = 'missed_runaway'; statusIcon = '🚀'; }

    // Dynamic Outcome / Profit & Loss Badge by Suggested Trades
    let pnlHtml = '—';
    const rVal = (t.r_multiple !== undefined && t.r_multiple !== null) ? Number(t.r_multiple) : null;
    const tradeLabel = t.trade_label || (t.trade_type === 'OPTIONS' ? 'Options Spread' : 'Shares');

    if (statusUpper === 'TARGET_HIT' || statusUpper === 'COMPLETED') {
      const dollarGain = t.target_1_dollar || t.trade_dollar_pnl;
      const dollarGainStr = (dollarGain !== undefined && dollarGain !== null && Number(dollarGain) > 0) ? `+$${Number(dollarGain).toFixed(0)} (100sh)` : '';
      if (rVal !== null) {
        const rStr = Math.abs(rVal).toFixed(2);
        pnlHtml = `
          <div style="display:flex; flex-direction:column; gap:2px;">
            <span class="pill" style="color:#10b981; background:rgba(16,185,129,0.18); border:1px solid #10b981; font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11.5px;" title="Realized win on suggested trade ${tradeLabel}">
              +${rStr} R WIN 🏆
            </span>
            ${dollarGainStr ? `<span style="font-family:'JetBrains Mono',monospace; font-size:10px; font-weight:700; color:#10b981;">${dollarGainStr}</span>` : ''}
            <span style="font-size:10px; color:var(--text-muted); font-weight:700;">
              ${tradeLabel}
            </span>
          </div>
        `;
      } else {
        pnlHtml = `
          <div style="display:flex; flex-direction:column; gap:2px;">
            <span class="pill" style="color:#10b981; background:rgba(16,185,129,0.18); border:1px solid #10b981; font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11.5px;" title="Target reached on ${tradeLabel}">
              TARGET HIT 🏁
            </span>
            ${dollarGainStr ? `<span style="font-family:'JetBrains Mono',monospace; font-size:10px; font-weight:700; color:#10b981;">${dollarGainStr}</span>` : ''}
            <span style="font-size:10px; color:var(--text-muted); font-weight:700;">
              ${tradeLabel}
            </span>
          </div>
        `;
      }
    } else if (statusUpper === 'INVALIDATED' || statusUpper === 'STOP_BREACHED' || statusUpper === 'STOPPED') {
      if (rVal !== null) {
        const isZeroR = (Math.abs(rVal) < 0.01);
        const lossStr = isZeroR ? '0.00 R UNFILLED' : `-${Math.abs(rVal).toFixed(2)} R STOP 🛑`;
        const pillColor = isZeroR ? '#94a3b8' : '#f43f5e';
        const pillBg = isZeroR ? 'rgba(148,163,184,0.18)' : 'rgba(244,63,94,0.18)';
        const pillBorder = isZeroR ? '#94a3b8' : '#f43f5e';
        pnlHtml = `
          <div style="display:flex; flex-direction:column; gap:2px;">
            <span class="pill" style="color:${pillColor}; background:${pillBg}; border:1px solid ${pillBorder}; font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11.5px;" title="${isZeroR ? 'Invalidated before fill' : 'Defined stop loss'} on ${tradeLabel}">
              ${lossStr}
            </span>
            <span style="font-size:10px; color:var(--text-muted); font-weight:700;">
              ${tradeLabel}
            </span>
          </div>
        `;
      } else {
        pnlHtml = `
          <div style="display:flex; flex-direction:column; gap:2px;">
            <span class="pill" style="color:#94a3b8; background:rgba(148,163,184,0.18); border:1px solid #94a3b8; font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11.5px;" title="Invalidated before fill on ${tradeLabel}">
              UNFILLED 🛑
            </span>
            <span style="font-size:10px; color:var(--text-muted); font-weight:700;">
              ${tradeLabel}
            </span>
          </div>
        `;
      }
    } else if ((statusUpper === 'IN_TRADE' || statusUpper === 'IN_ZONE') && spot > 0) {
      const simEntry = Number(t.paper_fill || (!t.broker_held ? t.fill_price : 0) || entryMid || spot);
      const effEntry = (t.is_manage_holding && isOpenPos) ? posAvg : simEntry;
      const dollarPnl = t.trade_dollar_pnl !== undefined && t.trade_dollar_pnl !== null ? Number(t.trade_dollar_pnl) : null;
      const pnlSign = (dollarPnl !== null && dollarPnl >= 0) ? '+' : '-';
      const pnlColor = (dollarPnl !== null && dollarPnl >= 0) ? '#10b981' : '#f43f5e';
      const pnlBg = (dollarPnl !== null && dollarPnl >= 0) ? 'rgba(16,185,129,0.14)' : 'rgba(244,63,94,0.14)';
      const pnlBorder = (dollarPnl !== null && dollarPnl >= 0) ? 'rgba(16,185,129,0.45)' : 'rgba(244,63,94,0.45)';
      const isShortRow = String(t.side || '').toUpperCase() === 'SHORT';
      const perShDelta = isShortRow ? (effEntry - spot) : (spot - effEntry);
      const perShareStr = (effEntry && spot > 0) ? `${perShDelta >= 0 ? '+' : '-'}$${Math.abs(perShDelta).toFixed(2)}/sh` : '';
      const dollarStr = dollarPnl !== null ? `${pnlSign}$${Math.abs(dollarPnl).toFixed(0)} <span style="font-size:9px; opacity:0.85;">(${perShareStr})</span>` : '';

      if (t.is_manage_holding && isOpenPos) {
        pnlHtml = `
          <div style="display:flex; flex-direction:column; gap:2px;">
            <span class="pill cyan" style="font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11px;" title="Held in Schwab (${posQty} sh @ $${posAvg.toFixed(2)})">
              🏦 BROKER HOLD
            </span>
            ${dollarStr ? `<span style="font-family:'JetBrains Mono',monospace; font-size:10px; font-weight:700; color:${pnlColor};">${dollarStr}</span>` : ''}
            <span style="font-size:10px; color:var(--text-muted); font-weight:700;">
              Basis $${posAvg.toFixed(2)} (${posQty} sh)
            </span>
          </div>
        `;
      } else if (rVal !== null) {
        const rStr = Math.abs(rVal).toFixed(2);
        const modeTag = t.is_paper_open ? 'PAPER LIVE 📄' : 'R LIVE ⚡';
        pnlHtml = `
          <div style="display:flex; flex-direction:column; gap:2px;">
            <span class="pill" style="color:${pnlColor}; background:${pnlBg}; border:1px solid ${pnlBorder}; font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11.5px;" title="Live theoretical value on suggested trade ${tradeLabel}${effEntry ? ' (fill $' + Number(effEntry).toFixed(2) + ')' : ''}">
              ${rVal >= 0 ? '+' : '-'}${rStr} ${modeTag}
            </span>
            ${dollarStr ? `<span style="font-family:'JetBrains Mono',monospace; font-size:10px; font-weight:700; color:${pnlColor};">${dollarStr}</span>` : ''}
            <span style="font-size:10px; color:var(--text-muted); font-weight:700;">
              ${tradeLabel}
            </span>
          </div>
        `;
      } else {
        const pillText = (statusUpper === 'IN_TRADE' || t.is_paper_open) ? `📄 PAPER @ $${Number(effEntry).toFixed(2)}` : 'IN ZONE 🎯';
        pnlHtml = `
          <div style="display:flex; flex-direction:column; gap:2px;">
            <span class="pill in_zone" style="font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11px;">
              ${pillText}
            </span>
            ${dollarStr ? `<span style="font-family:'JetBrains Mono',monospace; font-size:10px; font-weight:700; color:${pnlColor};">${dollarStr}</span>` : ''}
            <span style="font-size:10px; color:var(--text-muted); font-weight:700;">
              ${tradeLabel}
            </span>
          </div>
        `;
      }
    } else if (statusUpper === 'MISSED_RUNAWAY') {
      pnlHtml = `
        <div style="display:flex; flex-direction:column; gap:2px;">
          <span class="pill" style="color:#c084fc; background:rgba(168,85,247,0.18); border:1px solid #a855f7; font-weight:800; font-family:'JetBrains Mono',monospace; font-size:11px;" title="Price escaped before filling entry">
            MISSED RUNAWAY 🏃
          </span>
          <span style="font-size:10px; color:var(--text-muted); font-weight:600;">
            ${tradeLabel}
          </span>
        </div>
      `;
    } else {
      pnlHtml = `
        <div style="display:flex; flex-direction:column; gap:2px;">
          <span style="font-family:'JetBrains Mono',monospace; font-size:11.5px; font-weight:700; color:var(--cyan-glow);">
            ${rVal !== null ? `${rVal >= 0 ? '+' : ''}${rVal.toFixed(2)} R` : '—'}
          </span>
          <span style="font-size:10px; color:var(--text-muted); font-weight:600;">
            ${tradeLabel} ${t.rr_ratio ? `(${t.rr_ratio}:1 R:R)` : ''}
          </span>
        </div>
      `;
    }

    const optionsText = t.options_summary || 'No options plan defined';
    const isOptionsActionable = Boolean(t.options_actionable && optionsText !== 'No options plan defined' && !optionsText.includes('None'));
    const optionsBadgeHtml = isOptionsActionable
      ? `<span class="pill" style="font-size:9.5px; padding:1px 5px; background:rgba(16,185,129,0.2); border:1px solid rgba(16,185,129,0.5); color:var(--emerald-light); font-weight:700; margin-right:5px;">⚡ ACTIONABLE</span>`
      : '';

    const ideasCount = (t.trade_ideas || []).length;
    const ideasBtnBg = isIdeasOpen ? 'background:rgba(6,182,212,0.25); border:1px solid var(--cyan); color:#38bdf8;' : 'background:rgba(6,182,212,0.08); border:1px solid rgba(6,182,212,0.35); color:var(--cyan);';

    const _escW = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    const layersObj = (t.layers && Array.isArray(t.layers.tranches) && t.layers.tranches.length) ? t.layers : null;
    const trancheLadderHtml = layersObj ? (() => {
      const chips = layersObj.tranches.map(tr => {
        const st = String(tr.status || 'ARMED').toUpperCase();
        const col = st === 'FILLED' ? '#10b981' : (st === 'DEFERRED' ? '#f59e0b' : (st === 'CANCELED' ? '#94a3b8' : '#38bdf8'));
        const px = Number(st === 'FILLED' && tr.fill_price ? tr.fill_price : tr.price || 0).toFixed(2);
        return `<span class="pill" style="font-size:9px; padding:1px 6px; font-family:'JetBrains Mono',monospace; font-weight:800; color:${col}; border:1px solid ${col};" title="${_escW(tr.note || '')}">L${tr.n} ${_escW(st)} ${tr.shares}sh@$${px}</span>`;
      }).join(' ');
      const bAvg = layersObj.blended_avg ? ` · Basis $${Number(layersObj.blended_avg).toFixed(2)} (${layersObj.filled_shares || 0} sh)` : '';
      const beTag = (layersObj.blended_avg && Number(layersObj.stop || 0) >= Number(layersObj.blended_avg) - 0.01) ? ' · 🔒 STOP=BE' : '';
      const lastEv = (Array.isArray(layersObj.events) && layersObj.events.length) ? layersObj.events[layersObj.events.length - 1] : null;
      return `
        <div style="margin-bottom:10px; padding:8px 12px; background:var(--bg-subtle); border:1px solid var(--border); border-left:3px solid #10b981; border-radius:4px;">
          <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:6px; margin-bottom:5px;">
            <span style="font-size:11px; font-weight:800; color:var(--text-main);">🪜 Stateful Tranche Ladder${_escW(bAvg)}${_escW(beTag)}</span>
            <span style="font-size:10px; font-family:'JetBrains Mono',monospace; color:var(--text-muted);">Stop $${Number(layersObj.stop || 0).toFixed(2)} · T1 $${Number(layersObj.target_1 || 0).toFixed(2)} · 1R Risk $${Number(layersObj.risk_usd_if_all_fill || 0).toFixed(0)}</span>
          </div>
          <div style="display:flex; flex-wrap:wrap; gap:5px;">${chips}</div>
          ${lastEv ? `<div style="font-size:10px; color:var(--cyan); margin-top:4px; font-family:'JetBrains Mono',monospace;">${_escW(lastEv.note || '')}</div>` : ''}
        </div>`;
    })() : '';

    const drawerHtml = isIdeasOpen ? `
      <tr class="trade-ideas-row">
        <td colspan="13" style="padding:14px 18px; background:var(--bg-card); border-top:1px solid var(--border); border-bottom:1px solid var(--border);">
          <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:10px; flex-wrap:wrap; gap:8px;">
            <div style="display:flex; align-items:center; gap:8px;">
              <span style="font-size:14px;">⚡</span>
              <span style="font-family:'Outfit',sans-serif; font-size:13px; font-weight:800; color:var(--text-main); letter-spacing:0.2px;">Tactical Trade Ideas & Action Gameplan for ${sym}</span>
              ${isOpenPos ? `<span class="pill cyan" style="font-size:9.5px; padding:1px 6px;">💼 Active Position (${posQty} shs @ $${posAvg.toFixed(2)})</span>` : `<span class="pill green" style="font-size:9.5px; padding:1px 6px;">🎯 Stalking Setup</span>`}
            </div>
            <div style="display:flex; align-items:center; gap:8px;">
              <button class="btn secondary" onclick="AppSwing.openPlanExecution('${sym}', '${t.date}')" style="padding:3px 9px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; border-radius:2px; color:var(--blue); cursor:pointer;">💬 Consult Copilot</button>
              <button class="btn secondary" onclick="AppWatchlist.toggleTradeIdeas('${sym}')" style="padding:3px 9px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; border-radius:2px;">✕ Close</button>
            </div>
          </div>
          ${trancheLadderHtml}
          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:10px;">
            ${(t.trade_ideas || []).map(idea => `
              <div style="background:var(--bg-subtle); border:1px solid var(--border); border-left:3px solid var(--cyan); border-radius:3px; padding:10px 12px; display:flex; flex-direction:column; gap:5px;">
                <div style="display:flex; align-items:center; justify-content:space-between;">
                  <span style="font-family:var(--font-sans); font-weight:800; font-size:11.5px; color:var(--text-main);">${idea.title}</span>
                  <span class="pill ${idea.color || 'cyan'}" style="font-size:9.5px; padding:1px 5px; font-weight:800;">${idea.badge}</span>
                </div>
                <p style="font-size:11px; color:var(--text-muted); line-height:1.45; margin:0;">${idea.action}</p>
                ${idea.metrics ? `<div style="font-family:'JetBrains Mono',monospace; font-size:10.5px; color:var(--cyan); margin-top:2px; font-weight:700;">${idea.metrics}</div>` : ''}
              </div>
            `).join('')}
          </div>
        </td>
      </tr>
    ` : '';

    const compW = window.AppUtils ? AppUtils.getCompanyName(t.ticker) : t.ticker;
    const compTitle = (compW || t.ticker).replace(/"/g, '&quot;');
    const verdict = String(t.verdict || (t.parsed_json && t.parsed_json.judge_verdict) || '--').trim();
    const lane = (t.setup_lane && !['DEFAULT', 'None'].includes(t.setup_lane)) ? t.setup_lane : '';
    const vKey = this._radarDecisionKey(t);
    const vColor = { ENTER: '#059669', ARMED: '#0891b2', STALK: '#d97706', WATCH: '#d97706', HOLD: '#2563eb', TRIM: '#ea580c', SKIP: '#6b7280', OTHER: '#6b7280' }[vKey] || '#6b7280';
    const actionLabel = String(t.decision_label || '--').trim();
    const actionKey = this._actionKey(t);
    const aColor = { BUY_ON_PULLBACK: '#0891b2', BUY_NOW: '#059669', WAIT: '#d97706', AVOID: '#6b7280', HOLD: '#2563eb', TRIM: '#ea580c', SELL_ON_RALLY: '#dc2626', SELL_NOW: '#dc2626', SELL: '#dc2626', EXIT: '#dc2626', NONE: '#6b7280', OTHER: '#6b7280' }[actionKey] || '#6b7280';

    return `
      <tr ${isOpenPos ? 'style="background:rgba(6,182,212,0.03);"' : ''}>
        <td>
          <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
            <span class="ticker-cell-sym" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')" style="cursor:pointer; color:#38bdf8;" title="${compTitle} ($${t.ticker}) - Click to open Dossier" data-ticker="${t.ticker}">${t.ticker}</span>
            <a href="/research/${t.ticker}" target="_blank" onclick="event.stopPropagation()" style="text-decoration:none; font-size:11px; color:var(--cyan); opacity:0.8; margin-left:-2px;" title="Open direct URL /research/${t.ticker} in new tab">🔗</a>
            ${(t.side === 'SHORT' || (stop > 0 && entryHigh > 0 && stop > entryHigh)) ? `<span class="pill red" style="font-size:9.5px; padding:1px 5px; font-weight:800;">🔴 SHORT</span>` : ''}
            ${isOpenPos ? `<span class="pill cyan" style="font-size:9.5px; padding:1px 5px; font-weight:800;" title="You hold an active position in ${t.ticker}">💼 ${posQty} SHS</span>` : ''}
            ${this.isReversalSetup(t) ? `<span class="pill purple" style="font-size:9.5px; padding:1px 5px; font-weight:800; background:rgba(168,85,247,0.18); border:1px solid #a855f7; color:#c084fc;" title="V-Bottom Reversal / Quiet Institutional Accumulation Footprint">🐳 Smart Money</span>` : ''}
            ${(window.AppUtils && window.AppUtils.tradeStateBadge ? window.AppUtils.tradeStateBadge : () => '')(t.trade_state, 9.5)}
            <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')" style="padding:2px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; background:rgba(6,182,212,0.1); border:1px solid rgba(6,182,212,0.4); color:var(--cyan); cursor:pointer; border-radius:2px; display:inline-flex; align-items:center; gap:4px;" title="Open ${t.ticker} Research Dossier">
              📑 Dossier
            </button>
            <a href="/options-flow?ticker=${encodeURIComponent(t.ticker)}" target="_blank" class="btn secondary" style="padding:2px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; text-decoration:none; color:var(--cyan); border:1px solid rgba(6,182,212,0.35); border-radius:2px; display:inline-flex; align-items:center; gap:2px;" title="Inspect Institutional Whale Options Flow for ${t.ticker}">
              🌊 Flow ↗
            </a>
            <button class="btn secondary" onclick="AppSwing.openTradingViewModal('${t.ticker}', 'D')" style="padding:2px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; background:var(--bg-subtle); border:1px solid var(--border); color:var(--text-main); cursor:pointer; border-radius:2px; display:inline-flex; align-items:center; gap:4px;" title="Open Real-Time Interactive TradingView Chart">
              📈 Chart
            </button>
          </div>
        </td>
        <td>
          ${t.research_timestamp && t.research_timestamp.includes('T') ? `
            <div style="display:flex; flex-direction:column; gap:1px;">
              <span class="pill" style="font-size:10.5px;">${t.research_timestamp.split('T')[0]}</span>
              <span style="font-size:9.5px; color:var(--text-muted); font-family:var(--font-mono);">${t.research_timestamp.split('T')[1].slice(0, 5)}</span>
            </div>
          ` : `<span class="pill" style="font-size:10.5px;">${t.date || 'N/A'}</span>`}
        </td>
        <td>
          <span style="font-family:'JetBrains Mono',monospace; font-weight:800; color:var(--cyan); font-size:13.5px;">
            $${spot > 0 ? spot.toFixed(2) : '--.--'}
          </span>
        </td>
        <td>
          ${pnlHtml}
        </td>
        <td>
          <span style="font-family:'JetBrains Mono',monospace; font-weight:600; color:var(--amber-light);">
            $${entryLow > 0 ? entryLow.toFixed(2) : '--'} - $${entryHigh > 0 ? entryHigh.toFixed(2) : '--'}
          </span>
        </td>
        <td>
          <span class="dist-pill ${distBadgeClass}">${distText}</span>
        </td>
        <td>
          <span style="font-family:'JetBrains Mono',monospace; font-weight:600; color:var(--rose-light);">
            $${stop > 0 ? stop.toFixed(2) : '--'}
          </span>
          ${t.risk_dollar ? `<div style="font-size:9.5px; color:var(--rose-light); opacity:0.85;">-$${Number(t.risk_dollar).toFixed(0)} <span style="font-size:8.5px; opacity:0.8;">(100sh)</span></div>` : ''}
        </td>
        <td>
          <span style="font-family:'JetBrains Mono',monospace; font-size:11.5px;">
            <span style="color:var(--emerald-light); font-weight:700;">$${t1 > 0 ? t1.toFixed(2) : '--'}</span>
            <span style="color:var(--text-muted);"> / </span>
            <span style="color:var(--cyan); font-weight:700;">$${t2 > 0 ? t2.toFixed(2) : '--'}</span>
          </span>
          ${t.target_1_dollar ? `<div style="font-size:9.5px; color:var(--emerald-light); font-weight:700;">+$${Number(t.target_1_dollar).toFixed(0)} <span style="font-size:8.5px; opacity:0.8;">(100sh)</span></div>` : ''}
        </td>
        <td>
          ${this.actionBadge(t, false) || `<span class="status-badge-lg ${statusBadgeClass}">${statusIcon} ${statusUpper}</span>`}
        </td>
        <td style="max-width:170px; white-space:normal; line-height:1.35;">
          <span class="pill" style="font-size:9.5px; font-weight:800; color:${vColor}; background:var(--bg-subtle); border:1px solid var(--border);">${verdict}</span>
          ${lane ? `<span class="pill" style="font-size:9px; padding:1px 5px; font-weight:700; margin-left:3px;">${lane}</span>` : ''}
        </td>
        <td style="max-width:150px; white-space:normal; line-height:1.35;">
          <span class="pill" style="font-size:9.5px; font-weight:800; color:${aColor}; background:var(--bg-subtle); border:1px solid var(--border);">${actionLabel}</span>
        </td>
        <td style="max-width:260px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${optionsText}">
          ${optionsBadgeHtml}<span style="font-size:11.5px; color:var(--text-muted); font-family:var(--font-mono);">${optionsText}</span>
        </td>
        <td>
          <div style="display:flex; align-items:center; gap:5px;">
            ${t.user_taken ? `
              <button class="btn secondary" onclick="AppTrades.untakeTrade('${t.ticker}', ${t.id || 'null'})" style="padding:2px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; border-radius:2px; color:var(--emerald-light); border-color:rgba(16,185,129,0.5); background:rgba(16,185,129,0.15); cursor:pointer;" title="Personally logged fill (${posQty} shs @ $${Number(t.fill_price || entryMid || spot).toFixed(2)}). Click to untake.">
                💼 Taken ($${Number(t.fill_price || entryMid || spot).toFixed(2)})
              </button>
            ` : `
              ${t.broker_held ? `<span class="pill cyan" style="font-size:9.5px; padding:2px 6px; font-family:var(--font-mono); font-weight:800;" title="Live Schwab holding (${posQty} sh @ $${posAvg.toFixed(2)} avg)">🏦 Held</span>` : ''}
              ${(!t.broker_held && t.is_paper_open) ? `<span class="pill green" style="font-size:9.5px; padding:2px 6px; font-family:var(--font-mono); font-weight:800;" title="Auto-filled paper setup @ $${Number(t.fill_price || entryMid || spot).toFixed(2)}">📄 Paper</span>` : ''}
              ${!t.is_manage_holding ? `<button class="btn secondary" onclick="AppTrades.promptTakeTrade('${t.ticker}', ${entryMid || spot})" style="padding:2px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; border-radius:2px; color:var(--cyan); border-color:rgba(6,182,212,0.4); background:rgba(6,182,212,0.1); cursor:pointer;" title="Log your personal broker fill price &amp; shares">
                🎯 Take
              </button>` : ''}
            `}
            <button class="btn secondary" onclick="AppWatchlist.toggleTradeIdeas('${t.ticker}')" style="padding:2px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; border-radius:2px; ${ideasBtnBg}" title="View Actionable Trade Ideas for ${t.ticker}">
              💡 Ideas (${ideasCount})
            </button>
            <button class="btn secondary" onclick="AppWatchlist.deleteTarget('${t.ticker}', '${t.date}')" style="padding:2px 6px; font-size:10.5px; border-radius:2px; background:rgba(244,63,94,0.1); border:1px solid rgba(244,63,94,0.35); color:var(--rose-light);" title="Untrack ${t.ticker}">
              🗑️
            </button>
          </div>
        </td>
      </tr>
      ${drawerHtml}
    `;
  },

  renderTable(container, targets) {
    if (this._groupBy === 'date') {
      this.renderGroupedByDate(container, targets);
    } else if (this._groupBy === 'ticker') {
      this.renderGroupedByTicker(container, targets);
    } else if (this._groupBy === 'status') {
      this.renderGroupedByStatus(container, targets);
    } else {
      this.renderFlatTable(container, targets);
    }
  },

  renderFlatTable(container, targets) {
    const totalItems = targets.length;
    const pageSize = this._pageSize === 'all' ? totalItems : this._pageSize;
    const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
    if (this._currentPage > totalPages) this._currentPage = 1;

    const startIdx = (this._currentPage - 1) * pageSize;
    const pagedTargets = this._pageSize === 'all' ? targets : targets.slice(startIdx, startIdx + pageSize);

    const rowsHtml = pagedTargets.map(t => this.renderTargetRow(t)).join('');

    container.innerHTML = `
      <div class="watchlist-table-wrap">
        <table class="watchlist-table">
          ${this.renderTableHeader()}
          <tbody>
            ${rowsHtml}
          </tbody>
        </table>
      </div>
      ${this.renderPagination(totalItems, 'targets')}
    `;
  },

  renderGroupedByDate(container, targets) {
    const grouped = {};
    const dateOrder = [];
    targets.forEach(t => {
      const dt = t.date || 'Undated';
      if (!grouped[dt]) {
        grouped[dt] = [];
        dateOrder.push(dt);
      }
      grouped[dt].push(t);
    });

    dateOrder.sort((a, b) => b.localeCompare(a));

    const totalGroups = dateOrder.length;
    const pageSize = this._pageSize === 'all' ? totalGroups : this._pageSize;
    const totalPages = Math.max(1, Math.ceil(totalGroups / pageSize));
    if (this._currentPage > totalPages) this._currentPage = 1;

    const startIdx = (this._currentPage - 1) * pageSize;
    const pagedDates = this._pageSize === 'all' ? dateOrder : dateOrder.slice(startIdx, startIdx + pageSize);

    const groupsHtml = pagedDates.map(dateStr => {
      const groupTargets = grouped[dateStr];
      const inZoneCount = groupTargets.filter(t => (t.status || '').toUpperCase() === 'IN_ZONE').length;
      const inTradeCount = groupTargets.filter(t => (t.status || '').toUpperCase() === 'IN_TRADE').length;
      const stalkingCount = groupTargets.filter(t => (t.status || '').toUpperCase() === 'STALKING').length;
      const invalidCount = groupTargets.filter(t => (t.status || '').toUpperCase() === 'STOP_BREACHED' || ((t.status || '').toUpperCase() === 'INVALIDATED' && (t.r_multiple !== undefined && t.r_multiple !== null && Number(t.r_multiple) < 0))).length;
      const targetHitCount = groupTargets.filter(t => ['TARGET_HIT', 'COMPLETED'].includes((t.status || '').toUpperCase())).length;

      const dateNetR = groupTargets.reduce((acc, t) => {
        const val = t.r_multiple !== undefined && t.r_multiple !== null ? Number(t.r_multiple) : 0;
        return acc + val;
      }, 0);
      const datePnlSign = dateNetR >= 0 ? '+' : '-';
      const datePnlColor = dateNetR >= 0 ? '#10b981' : '#f43f5e';

      const groupId = `date-${dateStr}`;
      const isCollapsed = this._collapsedGroups.has(groupId);
      const rowsHtml = groupTargets.map(t => this.renderTargetRow(t)).join('');

      return `
        <div class="watch-group-section" id="group-date-${dateStr}">
          <div class="watch-group-header" onclick="AppWatchlist.toggleGroup('${groupId}')" title="Click to collapse or expand this date group">
            <div class="watch-group-title">
              <span class="watch-group-chevron">${isCollapsed ? '▶' : '▼'}</span>
              <span class="watch-group-icon">📅</span>
              <span class="watch-group-name">Research Date: <strong>${dateStr}</strong></span>
              <span class="pill cyan" style="font-size:10.5px; padding:2px 8px; font-weight:700;">${groupTargets.length} ${groupTargets.length === 1 ? 'Target' : 'Targets'}</span>
              ${dateNetR !== 0 ? `<span class="pill" style="font-size:10px; padding:2px 7px; font-weight:800; color:${datePnlColor}; background:rgba(${dateNetR >= 0 ? '16,185,129' : '244,63,94'},0.12); border:1px solid ${datePnlColor}; font-family:'JetBrains Mono',monospace;">${datePnlSign}${Math.abs(dateNetR).toFixed(2)}R</span>` : ''}
              ${targetHitCount > 0 ? `<span class="badge target_hit" style="font-size:10px; padding:2px 7px;">🏁 ${targetHitCount} Hit</span>` : ''}
              ${inZoneCount > 0 ? `<span class="badge in_zone" style="font-size:10px; padding:2px 7px;">🎯 ${inZoneCount} In Zone</span>` : ''}
              ${inTradeCount > 0 ? `<span class="badge in_trade" style="font-size:10px; padding:2px 7px;">💼 ${inTradeCount} In Trade</span>` : ''}
              ${stalkingCount > 0 ? `<span class="badge stalking" style="font-size:10px; padding:2px 7px;">⏳ ${stalkingCount} Stalking</span>` : ''}
              ${invalidCount > 0 ? `<span class="badge invalidated" style="font-size:10px; padding:2px 7px;">⚠️ ${invalidCount} Invalid</span>` : ''}
            </div>
            <div class="watch-group-actions">
              <span style="font-size:11px; color:var(--text-muted); font-weight:600;">
                ${isCollapsed ? '▶ Expand' : '▼ Collapse'}
              </span>
            </div>
          </div>
          ${!isCollapsed ? `
            <div class="watchlist-table-wrap">
              <table class="watchlist-table">
                ${this.renderTableHeader()}
                <tbody>
                  ${rowsHtml}
                </tbody>
              </table>
            </div>
          ` : ''}
        </div>
      `;
    }).join('');

    container.innerHTML = `
      <div style="display:flex; flex-direction:column; gap:12px;">
        ${groupsHtml}
      </div>
      ${this.renderPagination(totalGroups, 'date groups')}
    `;
  },

  renderGroupedByTicker(container, targets) {
    const grouped = {};
    const tickerOrder = [];
    targets.forEach(t => {
      const sym = (t.ticker || '').toUpperCase();
      if (!grouped[sym]) {
        grouped[sym] = [];
        tickerOrder.push(sym);
      }
      grouped[sym].push(t);
    });

    tickerOrder.sort((a, b) => a.localeCompare(b));

    const totalGroups = tickerOrder.length;
    const pageSize = this._pageSize === 'all' ? totalGroups : this._pageSize;
    const totalPages = Math.max(1, Math.ceil(totalGroups / pageSize));
    if (this._currentPage > totalPages) this._currentPage = 1;

    const startIdx = (this._currentPage - 1) * pageSize;
    const pagedTickers = this._pageSize === 'all' ? tickerOrder : tickerOrder.slice(startIdx, startIdx + pageSize);

    const groupsHtml = pagedTickers.map(sym => {
      const groupTargets = grouped[sym];
      const primary = groupTargets[0];
      const spot = Number(primary.last_price || 0);
      const isShort = (primary.side === 'SHORT' || (primary.tactical_stop > 0 && primary.entry_zone_high > 0 && primary.tactical_stop > primary.entry_zone_high));

      const compName = window.AppUtils ? AppUtils.getCompanyName(sym) : sym;
      const compTitle = (compName || sym).replace(/"/g, '&quot;');

      const dist = primary.distance_to_entry_pct;
      let distBadgeClass = 'far';
      let distText = 'N/A';
      if (dist !== null && dist !== undefined) {
        const absDist = Math.abs(dist);
        if (absDist <= 1.0) distBadgeClass = 'near';
        else if (absDist <= 3.0) distBadgeClass = 'moderate';
        else distBadgeClass = 'far';
        distText = `${dist >= 0 ? '+' : ''}${Number(dist).toFixed(2)}%`;
      }

      const statusUpper = (primary.status || 'STALKING').toUpperCase();
      let statusBadgeClass = 'stalking';
      let statusIcon = '⏳';
      if (statusUpper === 'IN_ZONE') { statusBadgeClass = 'in_zone'; statusIcon = '🎯'; }
      else if (statusUpper === 'IN_TRADE') { statusBadgeClass = 'in_trade'; statusIcon = '🎯'; }
      else if (statusUpper === 'INVALIDATED' || statusUpper === 'STOP_BREACHED') { statusBadgeClass = 'invalidated'; statusIcon = '⚠️'; }
      else if (statusUpper === 'TARGET_HIT' || statusUpper === 'COMPLETED') { statusBadgeClass = 'target_hit'; statusIcon = '🏁'; }
      else if (statusUpper === 'MISSED_RUNAWAY') { statusBadgeClass = 'missed_runaway'; statusIcon = '🏃'; }

      let tickerPnlBadge = '';
      const pR = primary.r_multiple !== undefined && primary.r_multiple !== null ? Number(primary.r_multiple) : 0;
      if (pR !== 0) {
        const rSign = pR >= 0 ? '+' : '-';
        const rColor = pR >= 0 ? '#10b981' : '#f43f5e';
        tickerPnlBadge = `<span class="pill" style="font-size:10px; padding:2px 7px; font-weight:800; color:${rColor}; background:rgba(${pR >= 0 ? '16,185,129' : '244,63,94'},0.12); border:1px solid ${rColor}; font-family:'JetBrains Mono',monospace;">${rSign}${Math.abs(pR).toFixed(2)}R (${primary.trade_label || ''})</span>`;
      }

      const ideasCount = (primary.trade_ideas || []).length;
      const isIdeasOpen = Boolean(this._activeTradeIdeasToggles && this._activeTradeIdeasToggles.has(sym));
      const ideasBtnBg = isIdeasOpen ? 'background:rgba(6,182,212,0.3); border-color:var(--cyan-glow);' : 'background:rgba(6,182,212,0.12); border-color:rgba(6,182,212,0.4);';

      const groupId = `ticker-${sym}`;
      const isCollapsed = this._collapsedGroups.has(groupId);
      const rowsHtml = groupTargets.map(t => this.renderTargetRow(t)).join('');

      return `
        <div class="watch-group-section" id="group-ticker-${sym}">
          <div class="watch-group-header" onclick="AppWatchlist.toggleGroup('${groupId}')" title="Click to collapse or expand ${sym}">
            <div class="watch-group-title">
              <span class="watch-group-chevron">${isCollapsed ? '▶' : '▼'}</span>
              <span class="watch-group-icon">🏷️</span>
              <span class="watch-group-name" style="color:#38bdf8; font-size:15px; letter-spacing:0.5px;">${sym}</span>
              <span style="font-size:12px; color:var(--text-muted); font-weight:600; max-width:180px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${compTitle}">${compName}</span>
              ${isShort ? `<span class="pill" style="font-size:9px; padding:1px 5px; font-weight:800; background:rgba(239,68,68,0.2); border:1px solid rgba(239,68,68,0.5); color:#f87171;">🔴 SHORT</span>` : ''}
              ${spot > 0 ? `<span style="font-family:'JetBrains Mono',monospace; font-weight:800; color:var(--cyan-glow); font-size:13.5px; margin-left:4px;">$${spot.toFixed(2)}</span>` : ''}
              ${tickerPnlBadge}
              <span class="dist-pill ${distBadgeClass}" style="font-size:10px; padding:2px 6px;">${distText}</span>
              ${this.actionBadge(primary, true) || `<span class="status-badge-lg ${statusBadgeClass}" style="font-size:10.5px; padding:2px 7px;">${statusIcon} ${statusUpper}</span>`}
              ${(window.AppUtils && window.AppUtils.tradeStateBadge ? window.AppUtils.tradeStateBadge : () => '')(primary.trade_state, 9.5)}
            </div>
            <div class="watch-group-actions" onclick="event.stopPropagation();">
              <button class="btn secondary" onclick="AppSwing.openReportModal('${primary.date}', '${sym}')" style="padding:2px 8px; font-size:11px; font-weight:700; color:var(--cyan-glow); background:rgba(6,182,212,0.12); border-color:rgba(6,182,212,0.4); cursor:pointer;" title="Open ${sym} Research Dossier">
                📑 Dossier
              </button>
              <button class="btn secondary" onclick="AppSwing.openTradingViewModal('${sym}', 'D')" style="padding:2px 7px; font-size:11px; font-weight:700; cursor:pointer;" title="Open Interactive Chart">
                📈 Chart
              </button>
              <button class="btn secondary" onclick="AppWatchlist.toggleTradeIdeas('${sym}')" style="padding:2px 8px; font-size:11px; font-weight:700; color:var(--cyan-glow); ${ideasBtnBg} cursor:pointer;" title="Trade Ideas">
                💡 Ideas (${ideasCount})
              </button>
              <span class="pill cyan" style="font-size:10px; padding:2px 6px; font-weight:700;">${groupTargets.length} ${groupTargets.length === 1 ? 'Record' : 'Records'}</span>
            </div>
          </div>
          ${!isCollapsed ? `
            <div class="watchlist-table-wrap">
              <table class="watchlist-table">
                ${this.renderTableHeader()}
                <tbody>
                  ${rowsHtml}
                </tbody>
              </table>
            </div>
          ` : ''}
        </div>
      `;
    }).join('');

    container.innerHTML = `
      <div style="display:flex; flex-direction:column; gap:12px;">
        ${groupsHtml}
      </div>
      ${this.renderPagination(totalGroups, 'tickers')}
    `;
  },

  renderGroupedByStatus(container, targets) {
    const statusDefs = [
      { key: 'IN_ZONE', name: 'IN ZONE — Entry Trigger Active', icon: '🎯', badgeClass: 'in_zone', borderColor: '#10b981' },
      { key: 'IN_TRADE', name: 'IN TRADE — Active Portfolio Positions', icon: '💼', badgeClass: 'in_trade', borderColor: '#06b6d4' },
      { key: 'STALKING', name: 'WAITING — Monitoring Price Action', icon: '⏳', badgeClass: 'stalking', borderColor: '#f59e0b' },
      { key: 'TARGET_HIT', name: 'TARGET HIT — Tactical Targets Reached', icon: '🏁', badgeClass: 'target_hit', borderColor: '#3b82f6' },
      { key: 'MISSED_RUNAWAY', name: 'MISSED RUNAWAY — Price Escaped Entry Zone', icon: '🏃', badgeClass: 'missed_runaway', borderColor: '#a855f7' },
      { key: 'INVALIDATED', name: 'INVALIDATED — Stop Breached / Thesis Void', icon: '⚠️', badgeClass: 'invalidated', borderColor: '#ef4444' }
    ];

    const grouped = {};
    targets.forEach(t => {
      const st = (t.status || 'STALKING').toUpperCase();
      if (!grouped[st]) grouped[st] = [];
      grouped[st].push(t);
    });

    const activeStatuses = statusDefs.filter(def => grouped[def.key] && grouped[def.key].length > 0);
    Object.keys(grouped).forEach(k => {
      if (!statusDefs.find(d => d.key === k)) {
        activeStatuses.push({ key: k, name: k, icon: '📌', badgeClass: 'stalking', borderColor: '#64748b' });
      }
    });

    const groupsHtml = activeStatuses.map(def => {
      const groupTargets = grouped[def.key];
      const groupId = `status-${def.key}`;
      const isCollapsed = this._collapsedGroups.has(groupId);
      const rowsHtml = groupTargets.map(t => this.renderTargetRow(t)).join('');

      return `
        <div class="watch-group-section" id="group-status-${def.key}">
          <div class="watch-group-header" onclick="AppWatchlist.toggleGroup('${groupId}')" style="border-left-color:${def.borderColor};" title="Click to collapse or expand ${def.name}">
            <div class="watch-group-title">
              <span class="watch-group-chevron">${isCollapsed ? '▶' : '▼'}</span>
              <span class="watch-group-icon">${def.icon}</span>
              <span class="watch-group-name">${def.name}</span>
              <span class="badge ${def.badgeClass}" style="font-size:10.5px; padding:2px 8px; font-weight:800;">
                ${groupTargets.length} ${groupTargets.length === 1 ? 'Target' : 'Targets'}
              </span>
            </div>
            <div class="watch-group-actions">
              <span style="font-size:11px; color:var(--text-muted); font-weight:600;">
                ${isCollapsed ? '▶ Expand' : '▼ Collapse'}
              </span>
            </div>
          </div>
          ${!isCollapsed ? `
            <div class="watchlist-table-wrap">
              <table class="watchlist-table">
                ${this.renderTableHeader()}
                <tbody>
                  ${rowsHtml}
                </tbody>
              </table>
            </div>
          ` : ''}
        </div>
      `;
    }).join('');

    container.innerHTML = `
      <div style="display:flex; flex-direction:column; gap:12px;">
        ${groupsHtml}
      </div>
      <div class="watchlist-pagination-bar">
        <div style="font-size:12px; color:var(--text-muted); font-weight:600;">
          Showing all <strong>${activeStatuses.length}</strong> status groups (<strong>${targets.length}</strong> total targets)
        </div>
        <div class="pagination-nav">
          <span class="pill cyan" style="font-size:11px; padding:3px 9px;">All Categories Active</span>
        </div>
      </div>
    `;
  },

  renderPagination(totalCount, unitLabel = 'targets') {
    if (totalCount <= 0) return '';
    const pageSize = this._pageSize === 'all' ? totalCount : this._pageSize;
    const totalPages = Math.max(1, Math.ceil(totalCount / pageSize));
    const currentPage = Math.min(this._currentPage, totalPages);

    if (this._pageSize === 'all' || totalPages <= 1) {
      return `
        <div class="watchlist-pagination-bar">
          <div style="font-size:12px; color:var(--text-muted); font-weight:600;">
            Showing all <strong>${totalCount}</strong> ${unitLabel}
          </div>
          <div class="pagination-nav">
            <span class="pill cyan" style="font-size:11px; padding:3px 9px;">Page 1 of 1</span>
          </div>
        </div>
      `;
    }

    const startIdx = (currentPage - 1) * pageSize + 1;
    const endIdx = Math.min(currentPage * pageSize, totalCount);

    let pages = [];
    if (totalPages <= 7) {
      for (let i = 1; i <= totalPages; i++) pages.push(i);
    } else {
      pages.push(1);
      if (currentPage > 3) pages.push('...');
      const start = Math.max(2, currentPage - 1);
      const end = Math.min(totalPages - 1, currentPage + 1);
      for (let i = start; i <= end; i++) pages.push(i);
      if (currentPage < totalPages - 2) pages.push('...');
      pages.push(totalPages);
    }

    const pageButtonsHtml = pages.map(p => {
      if (p === '...') return `<span style="padding:0 4px; color:var(--text-muted); font-size:12px;">...</span>`;
      const isActive = p === currentPage;
      return `
        <button class="btn secondary pagination-btn ${isActive ? 'active' : ''}" 
                onclick="AppWatchlist.setPage(${p})" 
                ${isActive ? 'disabled' : ''}>
          ${p}
        </button>
      `;
    }).join('');

    return `
      <div class="watchlist-pagination-bar">
        <div style="font-size:12px; color:var(--text-muted); font-weight:600;">
          Showing <strong>${startIdx}–${endIdx}</strong> of <strong>${totalCount}</strong> ${unitLabel}
        </div>
        <div class="pagination-nav">
          <button class="btn secondary pagination-btn" onclick="AppWatchlist.setPage(1)" ${currentPage === 1 ? 'disabled' : ''} title="First Page">⏮</button>
          <button class="btn secondary pagination-btn" onclick="AppWatchlist.setPage(${currentPage - 1})" ${currentPage === 1 ? 'disabled' : ''} title="Previous Page">◀ Prev</button>
          ${pageButtonsHtml}
          <button class="btn secondary pagination-btn" onclick="AppWatchlist.setPage(${currentPage + 1})" ${currentPage === totalPages ? 'disabled' : ''} title="Next Page">Next ▶</button>
          <button class="btn secondary pagination-btn" onclick="AppWatchlist.setPage(${totalPages})" ${currentPage === totalPages ? 'disabled' : ''} title="Last Page">⏭</button>
        </div>
      </div>
    `;
  },

  renderCards(container, targets) {
    // Render visual cards grouped by date
    const grouped = {};
    targets.forEach(t => {
      const dt = t.date || 'Undated';
      if (!grouped[dt]) grouped[dt] = [];
      grouped[dt].push(t);
    });

    const sortedDates = Object.keys(grouped).sort((a, b) => b.localeCompare(a));

    container.innerHTML = sortedDates.map(dateStr => {
      const groupTargets = grouped[dateStr];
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
        const stop = (t.tactical_stop !== null && t.tactical_stop !== undefined) ? Number(t.tactical_stop) : null;
        const entry = (t.entry_zone_high !== null && t.entry_zone_high !== undefined) ? Number(t.entry_zone_high) : (spot > 0 ? spot : null);
        const t1 = (t.target_1 !== null && t.target_1 !== undefined) ? Number(t.target_1) : null;
        const t2 = (t.target_2 !== null && t.target_2 !== undefined) ? Number(t.target_2) : null;

        const stopStr = stop !== null ? `$${stop.toFixed(2)}` : 'n/a';
        const entryStr = entry !== null ? `$${entry.toFixed(2)}` : 'n/a';
        const spotStr = spot > 0 ? `$${spot.toFixed(2)}` : 'n/a';
        const t1Str = t1 !== null ? `$${t1.toFixed(2)}` : 'n/a';
        const t2Str = t2 !== null ? `$${t2.toFixed(2)}` : 'n/a';
        const zLow = t.entry_zone_low ?? t.entry_low;
        const zHigh = t.entry_zone_high ?? t.entry_high;
        const zoneStr = (zLow !== null && zLow !== undefined && zHigh !== null && zHigh !== undefined)
          ? `$${Number(zLow).toFixed(2)} - $${Number(zHigh).toFixed(2)}`
          : 'n/a';

        const compR = window.AppUtils ? AppUtils.getCompanyName(t.ticker) : t.ticker;
        const compTitle = (compR || t.ticker).replace(/"/g, '&quot;');

        return `
          <div class="target-card">
            <div class="target-header">
              <div class="target-sym">
                <span class="radar-ticker-sym" title="${compTitle} ($${t.ticker}) · Click to open /research/${t.ticker}" data-ticker="${t.ticker}" style="cursor:pointer;" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')">${t.ticker}</span>
                <span class="spot-badge">${spotStr}</span>
                <span class="badge ${statusClass}">${t.status} (${distDisplay})</span>
              </div>
              <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')" style="padding:5px 12px; font-size:12px;">📑 Read Dossier</button>
            </div>
            
            <div class="price-ladder-box">
              <div class="price-ladder-labels">
                <span style="color:var(--rose-light);">Stop ${stopStr}</span>
                <span style="color:var(--amber-light);">Entry ${entryStr}</span>
                <span style="color:var(--cyan-glow); font-weight:700;">Spot ${spotStr}</span>
                <span style="color:var(--emerald-light);">T1 ${t1Str}</span>
                <span style="color:var(--violet-light);">T2 ${t2Str}</span>
              </div>
              <div class="price-ladder-track">
                <div class="price-ladder-progress" style="width: 100%;"></div>
              </div>
            </div>

            <div class="levels-row">
              <div class="level-col"><label>Entry Zone</label><span>${zoneStr}</span></div>
              <div class="level-col"><label>Tactical Stop</label><span style="color:var(--rose-light);">${stopStr}</span></div>
              <div class="level-col"><label>Target 1</label><span style="color:var(--emerald-light);">${t1Str}</span></div>
              <div class="level-col"><label>Target 2</label><span style="color:var(--cyan-glow);">${t2Str}</span></div>
            </div>
            <div class="options-snippet">
              <strong>Options Plan:</strong> ${optionsText}
            </div>
          </div>
        `;
      }).join('');

      return `
        <div class="date-accordion-card">
          <div class="date-accordion-head" style="cursor:default;">
            <div class="date-accordion-title">
              <span>📅 Research Date: <strong>${dateStr}</strong></span>
            </div>
            <div style="display:flex; align-items:center; gap:8px;">
              ${inZoneCount > 0 ? `<span class="badge in_zone" style="font-size:11px;">🎯 ${inZoneCount} In Zone</span>` : ''}
              ${stalkingCount > 0 ? `<span class="badge stalking" style="font-size:11px;">⏳ ${stalkingCount} Stalking</span>` : ''}
              <span class="pill cyan" style="font-size:11px; padding:3px 8px;">${groupTargets.length} Targets</span>
            </div>
          </div>
          <div class="date-accordion-body" style="display:grid;">
            ${cardsHtml}
          </div>
        </div>
      `;
    }).join('');
  },

  _radarSort: 'research_time',
  _radarFilter: 'ALL',
  _radarDecisionFilter: 'ALL',
  _radarDateFilter: 'ALL',
  _radarViewMode: 'table',

  setRadarSort(sortKey) {
    this._radarSort = sortKey || 'research_time';
    this.renderRadarWidget();
  },

  setRadarDateFilter(dateKey) {
    this._radarDateFilter = dateKey || 'ALL';
    this.renderRadarWidget();
  },

  setRadarViewMode(mode) {
    this._radarViewMode = mode === 'table' ? 'table' : 'cards';
    const cardsBtn = document.getElementById('radar-view-cards');
    const tableBtn = document.getElementById('radar-view-table');
    if (cardsBtn) cardsBtn.classList.toggle('active', this._radarViewMode === 'cards');
    if (tableBtn) tableBtn.classList.toggle('active', this._radarViewMode === 'table');
    this.renderRadarWidget();
  },

  setRadarFilter(filterKey) {
    this._radarFilter = filterKey || 'ALL';
    this._radarDecisionFilter = 'ALL';
    this._radarSearchQuery = '';
    this._clearSearchBox('radar-search-input');
    document.querySelectorAll('[data-radar-filter]').forEach(b => {
      b.classList.toggle('active', b.getAttribute('data-radar-filter') === this._radarFilter);
    });
    this.renderRadarWidget();
  },

  _radarDecisionKey(t) {
    const v = String(t.verdict || (t.parsed_json && t.parsed_json.judge_verdict) || '').toUpperCase().trim();
    if (v.startsWith('ENTER') || v.startsWith('BUY')) return 'ENTER';
    if (v.startsWith('ARMED')) return 'ARMED';
    if (v.startsWith('STALK')) return 'STALK';
    if (v.startsWith('WATCH')) return 'WATCH';
    if (v.startsWith('HOLD')) return 'HOLD';
    if (v.startsWith('TRIM')) return 'TRIM';
    if (['SKIP', 'CUT', 'STAND_ASIDE', 'AVOID', 'NO_TRADE', 'REJECT'].some(k => v.includes(k))) return 'SKIP';
    return 'OTHER';
  },

  setRadarDecisionFilter(key) {
    this._radarDecisionFilter = key || 'ALL';
    if (this._radarDecisionFilter !== 'ALL') {
      this._radarFilter = 'ALL';
      document.querySelectorAll('[data-radar-filter]').forEach(b => {
        b.classList.toggle('active', b.getAttribute('data-radar-filter') === 'ALL');
      });
    }
    this._radarSearchQuery = '';
    this._clearSearchBox('radar-search-input');
    this.renderRadarWidget();
  },

  filterRadar(query) {
    this._radarSearchQuery = (query || '').trim().toUpperCase();
    this.renderRadarWidget();
  },

  _formatResearchTime(tsStr, dateFallback) {
    if (!tsStr) return dateFallback ? `📅 ${dateFallback}` : '';
    try {
      const d = new Date(tsStr);
      if (isNaN(d.getTime())) return `📅 ${dateFallback || tsStr}`;
      const now = new Date();
      const isToday = d.toDateString() === now.toDateString();
      const timePart = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
      if (isToday) {
        return `⏱️ Today ${timePart}`;
      }
      const datePart = d.toLocaleDateString([], { month: 'short', day: 'numeric' });
      return `⏱️ ${datePart}, ${timePart}`;
    } catch (e) {
      return `📅 ${dateFallback || tsStr}`;
    }
  },

  _renderStatusBadge(st) {
    const s = String(st || '').toUpperCase();
    if (s === 'IN_ZONE') return '<span class="badge in_zone">🎯 IN ZONE</span>';
    if (s === 'IN_TRADE') return '<span class="badge in_trade" style="background:#e0e7ff; color:#3730a3; border:1px solid #c7d2fe; font-weight:800;">🎯 IN TRADE</span>';
    if (s.includes('TARGET')) return '<span class="badge target_hit">🏁 TARGET HIT</span>';
    if (s === 'MISSED_RUNAWAY') return '<span class="badge runaway">🚀 RUNAWAY</span>';
    if (s === 'INVALIDATED' || s === 'STOP_BREACHED') return '<span class="badge invalid">🛑 STOPPED</span>';
    if (s === 'LONG_TERM_WATCH') return '<span class="badge" style="background:#eef2ff; color:#3730a3; border:1px solid #c7d2fe; font-weight:800;">📊 LONG TERM</span>';
    if (s === 'SKIPPED_NO_PLAN') return '<span class="badge" style="background:#f3f4f6; color:#6b7280; border:1px solid #e5e7eb; font-weight:700;">SKIPPED</span>';
    return `<span class="badge stalking">⏳ ${s || 'WAITING'}</span>`;
  },

  renderRadarWidget() {
    const radarEl = document.getElementById('swing-radar-widget');
    if (!radarEl) return;

    const allTargets = this._allTargets || [];
    if (allTargets.length === 0) {
      const decisionEl = document.getElementById('radar-decision-chips');
      if (decisionEl) decisionEl.innerHTML = '<span style="font-size:11px; color:var(--text-muted);">No decisions</span>';
      radarEl.innerHTML = `
        <div style="color:var(--text-muted); font-size:13px; text-align:center; padding:24px;">
          No active research targets in database. Launch research or scan queue above to populate targets.
        </div>
      `;
      return;
    }

    // Sync Radar Date Dropdown
    const dateSelect = document.getElementById('radar-date-select');
    if (dateSelect) {
      const uniqueDates = [...new Set(allTargets.map(t => t.date).filter(Boolean))].sort().reverse();
      const currentVal = this._radarDateFilter || 'ALL';
      let opts = `<option value="ALL" ${currentVal === 'ALL' ? 'selected' : ''}>📅 All Dates (${allTargets.length})</option>`;
      uniqueDates.forEach(d => {
        const count = allTargets.filter(t => t.date === d).length;
        opts += `<option value="${d}" ${currentVal === d ? 'selected' : ''}>${d} (${count})</option>`;
      });
      dateSelect.innerHTML = opts;
      dateSelect.value = currentVal;
    }

    const zoneCount = allTargets.filter(t => (t.status || '').toUpperCase() === 'IN_ZONE').length;
    const intradeCount = allTargets.filter(t => this.isPaperTradeRow(t)).length;
    const myTradesCount = allTargets.filter(t => this.isBrokerOrTakenRow(t)).length;
    const stalkCount = allTargets.filter(t => (t.status || '').toUpperCase() === 'STALKING').length;
    const targetCount = allTargets.filter(t => (t.status || '').toUpperCase().includes('TARGET')).length;
    const runawayCount = allTargets.filter(t => (t.status || '').toUpperCase() === 'MISSED_RUNAWAY').length;
    const invalidCount = allTargets.filter(t => (t.status || '').toUpperCase() === 'INVALIDATED' || (t.status || '').toUpperCase() === 'STOP_BREACHED').length;

    const setBadge = (id, count) => {
      const el = document.getElementById(id);
      if (el) el.innerText = String(count);
    };
    setBadge('rf-count-all', allTargets.length);
    setBadge('rf-count-intrade', intradeCount);
    setBadge('rf-count-my-trades', myTradesCount);
    setBadge('rf-count-zone', zoneCount);
    setBadge('rf-count-stalk', stalkCount);
    setBadge('rf-count-target', targetCount);
    setBadge('rf-count-runaway', runawayCount);
    setBadge('rf-count-invalid', invalidCount);

    // Decision-summary chips (verdict categories from the research dossier)
    const decisionDefs = [
      ['ALL', 'All'], ['ENTER', 'ENTER'], ['ARMED', 'ARMED'], ['STALK', 'STALK'],
      ['WATCH', 'WATCH'], ['HOLD', 'HOLD'], ['TRIM', 'TRIM'], ['SKIP', 'SKIP'], ['OTHER', 'OTHER']
    ];
    const decisionCounts = {};
    decisionDefs.forEach(([k]) => { decisionCounts[k] = 0; });
    decisionCounts.ALL = allTargets.length;
    allTargets.forEach(t => {
      const k = this._radarDecisionKey(t);
      if (decisionCounts[k] !== undefined) decisionCounts[k]++;
    });
    const decisionEl = document.getElementById('radar-decision-chips');
    if (decisionEl) {
      decisionEl.innerHTML = decisionDefs
        .filter(([k]) => k === 'ALL' || decisionCounts[k] > 0)
        .map(([k, label]) => {
          const active = (this._radarDecisionFilter || 'ALL') === k;
          return `<button class="tab-pill-btn ${active ? 'active' : ''}" data-radar-decision="${k}" onclick="AppWatchlist.setRadarDecisionFilter('${k}')">${label} (${decisionCounts[k]})</button>`;
        }).join('');
    }

    // Apply Date Filter
    let targets = allTargets;
    if (this._radarSearchQuery) {
      // Apply search query filter if entered
      targets = targets.filter(t => this._matchesSearch(t, this._radarSearchQuery));
    } else {
      if (this._radarDateFilter && this._radarDateFilter !== 'ALL') {
        targets = targets.filter(t => t.date === this._radarDateFilter);
      }

      // Apply Status Filter Tab
      if (this._radarFilter === 'RESEARCHED') {
        targets = targets.filter(t => (t.status || '').toUpperCase() !== 'UNRESEARCHED');
      } else if (this._radarFilter === 'MY_TRADES') {
        targets = targets.filter(t => this.isBrokerOrTakenRow(t));
      } else if (this._radarFilter === 'IN_TRADE') {
        targets = targets.filter(t => this.isPaperTradeRow(t));
      } else if (this._radarFilter === 'IN_ZONE') {
        targets = targets.filter(t => (t.status || '').toUpperCase() === 'IN_ZONE');
      } else if (this._radarFilter === 'STALKING') {
        targets = targets.filter(t => (t.status || '').toUpperCase() === 'STALKING');
      } else if (this._radarFilter === 'TARGET_HIT') {
        targets = targets.filter(t => (t.status || '').toUpperCase().includes('TARGET'));
      } else if (this._radarFilter === 'MISSED_RUNAWAY') {
        targets = targets.filter(t => (t.status || '').toUpperCase() === 'MISSED_RUNAWAY');
      } else if (this._radarFilter === 'INVALIDATED') {
        targets = targets.filter(t => ['INVALIDATED', 'STOP_BREACHED', 'STOPPED'].includes((t.status || '').toUpperCase()));
      }

      // Apply decision-summary filter
      if (this._radarDecisionFilter && this._radarDecisionFilter !== 'ALL') {
        targets = targets.filter(t => this._radarDecisionKey(t) === this._radarDecisionFilter);
      }
    }

    if (targets.length === 0) {
      radarEl.innerHTML = `
        <div style="color:var(--text-muted); font-size:12.5px; text-align:center; padding:24px; background:var(--bg-subtle); border-radius:8px; border:1px dashed var(--border-subtle);">
          🔍 No targets matching active date (<strong>${this._radarDateFilter}</strong>), filter (<strong>${this._radarFilter}</strong>) or search "<strong>${this._radarSearchQuery || ''}</strong>".
        </div>
      `;
      return;
    }

    // Sort targets according to _radarSort
    const sorted = [...targets].sort((a, b) => {
      const sortMode = this._radarSort || 'research_time';
      if (sortMode === 'research_time') {
        const isResearchedA = a.status !== 'UNRESEARCHED' && a.research_timestamp && !String(a.research_timestamp).startsWith('1970');
        const isResearchedB = b.status !== 'UNRESEARCHED' && b.research_timestamp && !String(b.research_timestamp).startsWith('1970');
        if (isResearchedA && !isResearchedB) return -1;
        if (!isResearchedA && isResearchedB) return 1;
        const timeA = a.research_timestamp || a.updated_at || a.date || '';
        const timeB = b.research_timestamp || b.updated_at || b.date || '';
        return timeB.localeCompare(timeA); // Newest research time first
      } else if (sortMode === 'status') {
        const order = { 'IN_TRADE': 1, 'IN_ZONE': 2, 'TARGET_HIT': 3, 'TARGET_1_REACHED': 3, 'STALKING': 4, 'MISSED_RUNAWAY': 5, 'INVALIDATED': 6 };
        const rankA = order[(a.status || '').toUpperCase()] || 99;
        const rankB = order[(b.status || '').toUpperCase()] || 99;
        if (rankA !== rankB) return rankA - rankB;
        const timeA = a.research_timestamp || '';
        const timeB = b.research_timestamp || '';
        return timeB.localeCompare(timeA);
      } else if (sortMode === 'distance') {
        const distA = a.distance_to_entry_pct !== null && a.distance_to_entry_pct !== undefined ? Math.abs(a.distance_to_entry_pct) : 999;
        const distB = b.distance_to_entry_pct !== null && b.distance_to_entry_pct !== undefined ? Math.abs(b.distance_to_entry_pct) : 999;
        return distA - distB;
      } else if (sortMode === 'ticker_asc' || sortMode === 'ticker') {
        return (a.ticker || '').localeCompare(b.ticker || '');
      } else if (sortMode === 'ticker_desc') {
        return (b.ticker || '').localeCompare(a.ticker || '');
      } else if (sortMode === 'date_desc' || sortMode === 'date') {
        const dateA = a.date || '';
        const dateB = b.date || '';
        return dateB.localeCompare(dateA);
      } else if (sortMode === 'date_asc') {
        const dateA = a.date || '';
        const dateB = b.date || '';
        return dateA.localeCompare(dateB);
      } else {
        const dateA = a.date || '';
        const dateB = b.date || '';
        return dateB.localeCompare(dateA);
      }
    });

    // If Table view mode is active, render structured table
    if (this._radarViewMode === 'table') {
      radarEl.innerHTML = `
        <div style="overflow-x:auto;">
          <table class="data-table" style="width:100%; min-width:1150px; border-collapse:collapse; font-size:12px;">
            <thead>
              <tr style="background:var(--bg-subtle); border-bottom:1px solid var(--border);">
                <th style="text-align:left; padding:9px 10px; width:120px;">Ticker</th>
                <th style="text-align:left; padding:9px 10px; width:110px;">Date &amp; Time</th>
                <th style="text-align:center; padding:9px 10px; width:115px;">Status</th>
                <th style="text-align:left; padding:9px 10px; width:140px;">Decision</th>
                <th style="text-align:right; padding:9px 10px; width:85px;">Spot</th>
                <th style="text-align:right; padding:9px 10px; width:80px;">Dist %</th>
                <th style="text-align:left; padding:9px 10px; width:130px;">Limit Zone</th>
                <th style="text-align:left; padding:9px 10px; width:90px;">Stop</th>
                <th style="text-align:left; padding:9px 10px; width:130px;">Targets</th>
                <th style="text-align:left; padding:9px 10px;">Options Play</th>
                <th style="text-align:center; padding:9px 10px; width:120px;">Actions</th>
              </tr>
            </thead>
            <tbody>
              ${sorted.map(t => {
                const sym = (t.ticker || '').toUpperCase();
                const st = (t.status || 'STALKING').toUpperCase();
                const sBadge = this._renderStatusBadge(st);
                const spot = Number(t.last_price || 0);
                const spotStr = spot > 0 ? `$${spot.toFixed(2)}` : '--';
                const dist = t.distance_to_entry_pct;
                const distStr = (dist !== null && dist !== undefined) ? `${dist >= 0 ? '+' : ''}${Number(dist).toFixed(2)}%` : '--';
                const distColor = (dist !== null && Math.abs(dist) <= 1.0) ? 'var(--emerald)' : 'var(--text-muted)';
                const zLow = t.entry_zone_low ?? t.entry_low;
                const zHigh = t.entry_zone_high ?? t.entry_high;
                const zoneStr = (zLow !== null && zLow !== undefined && zHigh !== null && zHigh !== undefined)
                  ? `$${Number(zLow).toFixed(2)} – $${Number(zHigh).toFixed(2)}`
                  : '--';
                const stopStr = t.tactical_stop ? `$${Number(t.tactical_stop).toFixed(2)}` : '--';
                const targetsStr = (t.target_1 || t.target_2) ? `T1: $${t.target_1 || '--'}${t.target_2 ? ` · T2: $${t.target_2}` : ''}` : '--';
                const verdict = String(t.verdict || (t.parsed_json && t.parsed_json.judge_verdict) || '--').trim();
                const lane = (t.setup_lane && !['DEFAULT', 'None'].includes(t.setup_lane)) ? t.setup_lane : '';
                const vKey = this._radarDecisionKey(t);
                const vColor = { ENTER: '#059669', ARMED: '#0891b2', STALK: '#d97706', WATCH: '#d97706', HOLD: '#2563eb', TRIM: '#ea580c', SKIP: '#6b7280', OTHER: '#6b7280' }[vKey] || '#6b7280';
                return `
                  <tr style="border-bottom:1px solid var(--border); transition:background 0.15s ease;" onmouseenter="this.style.background='var(--bg-subtle)'" onmouseleave="this.style.background=''">
                    <td style="padding:8px 10px; font-weight:800; font-family:var(--font-mono);">
                      <span class="ticker-cell-sym tv-symbol-hover" onclick="AppSwing.openReportModal('${t.date}', '${sym}')" style="cursor:pointer; color:var(--cyan-glow);" data-ticker="${sym}">
                        ${sym}
                      </span>
                    </td>
                    <td style="padding:8px 10px; font-family:var(--font-mono); font-size:11px; color:var(--text-muted);">${t.date || '--'}</td>
                    <td style="padding:8px 10px; text-align:center;">${sBadge}</td>
                    <td style="padding:8px 10px; white-space:normal; line-height:1.35;">
                      <span class="pill" style="font-size:9.5px; font-weight:800; color:${vColor}; background:var(--bg-subtle); border:1px solid var(--border);">${verdict}</span>
                      ${lane ? `<span class="pill" style="font-size:9px; padding:1px 5px; font-weight:700; margin-left:4px;">${lane}</span>` : ''}
                    </td>
                    <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:700;">${spotStr}</td>
                    <td style="padding:8px 10px; text-align:right; font-family:var(--font-mono); font-weight:700; color:${distColor};">${distStr}</td>
                    <td style="padding:8px 10px; font-family:var(--font-mono); color:#059669; font-weight:700;">${zoneStr}</td>
                    <td style="padding:8px 10px; font-family:var(--font-mono); color:var(--rose); font-weight:700;">${stopStr}</td>
                    <td style="padding:8px 10px; font-family:var(--font-mono); color:var(--emerald); font-size:11px;">${targetsStr}</td>
                    <td style="padding:8px 10px; font-size:11.5px; max-width:240px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${t.options_summary || ''}">${t.options_summary || '--'}</td>
                    <td style="padding:8px 10px; text-align:center;">
                      <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${sym}')" style="padding:2px 7px; font-size:10.5px; font-weight:700; color:var(--cyan);">📑 Dossier</button>
                    </td>
                  </tr>
                `;
              }).join('')}
            </tbody>
          </table>
        </div>
      `;
      return;
    }

    const topTargets = (this._radarDateFilter !== 'ALL') ? sorted : sorted.slice(0, 15);

    const cardsHtml = topTargets.map(t => {
      const sym = (t.ticker || '').toUpperCase();
      const spot = Number(t.last_price || 0);
      const spotStr = spot > 0 ? `$${spot.toFixed(2)}` : '--.--';
      const timeBadge = this._formatResearchTime(t.research_timestamp, t.date);

      const dist = t.distance_to_entry_pct;
      const distStr = (dist !== null && dist !== undefined) ? `${dist >= 0 ? '+' : ''}${Number(dist).toFixed(2)}%` : '';
      const st = (t.status || '').toUpperCase();
      const chg = (t.net_change !== null && t.net_change !== undefined) ? Number(t.net_change) : null;
      const chgPct = (t.net_percent_change !== null && t.net_percent_change !== undefined) ? Number(t.net_percent_change) : null;
      const chgColor = (chg !== null && chg >= 0) ? '#059669' : '#dc2626';
      const chgStr = (chg !== null && chgPct !== null && spot > 0)
        ? `<span style="font-family:'JetBrains Mono',monospace; font-size:11px; color:${chgColor}; font-weight:700;">${chg >= 0 ? '+' : ''}${chg.toFixed(2)} (${chgPct >= 0 ? '+' : ''}${chgPct.toFixed(2)}%)</span>`
        : '';
      const schwabPill = (t.quote_source === 'SCHWAB')
        ? `<span class="pill green" style="font-size:8.5px; padding:1px 4px; font-weight:800; background:rgba(5,150,105,0.15); border:1px solid rgba(5,150,105,0.4); color:#059669;" title="Live Quote from Schwab">SCHWAB LIVE</span>`
        : '';

      const ideas = t.trade_ideas || [];
      const isIdeasOpen = Boolean(this._activeTradeIdeasToggles && this._activeTradeIdeasToggles.has(sym));
      const isOpen = Boolean(this._activeOpenCharts && this._activeOpenCharts.has(sym));
      const isSnap = Boolean(this._activeSnapshotToggles && this._activeSnapshotToggles.has(sym));
      const interval = this._inlineTvIntervals[sym] || 'D';
      const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
      const tvSrc = isOpen
        ? `https://s.tradingview.com/widgetembed/?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(interval)}&hidesidetoolbar=0&symboledit=1&saveimage=1&toolbarbg=f1f3f6&studies=%5B%5D&theme=${theme}&style=1&timezone=America%2FNew_York`
        : 'about:blank';

      // Check invalidation and actual stop status
      const invPrice = Number(t.invalidation_price || t.tactical_stop || 0);
      const isShort = (t.side || '').toUpperCase() === 'SHORT';
      const isActuallyStopped = invPrice > 0 && spot > 0 && (
        isShort ? (spot >= invPrice) : (spot <= invPrice)
      );
      const isTestingSupport = st === 'TESTING_SUPPORT';
      const isReclaimed = Boolean(t.reclaimed) || (!isActuallyStopped && (st === 'INVALIDATED' || st === 'STOP_BREACHED') && spot > 0);

      // Status & Hit Outcome Badge
      let statusBadge = '';
      if (st === 'IN_ZONE') {
        statusBadge = `<span class="badge in_zone">🎯 IN ENTRY ZONE (${distStr || 'Active'})</span>`;
      } else if (st === 'IN_TRADE') {
        statusBadge = `<span class="badge in_trade" style="background:#e0e7ff; color:#3730a3; border:1px solid #c7d2fe; font-weight:800;">🎯 IN TRADE</span>`;
      } else if (st.includes('TARGET') || st === 'TARGET_HIT') {
        const tVal = t.target_1 ? `$${Number(t.target_1).toFixed(2)}` : '';
        statusBadge = `<span class="badge target_hit">🏁 TARGET 1 HIT ${tVal}</span>`;
      } else if (st === 'MISSED_RUNAWAY') {
        const runawaySuffix = distStr ? ` (${distStr})` : ' (Past Target)';
        statusBadge = `<span class="badge runaway">🚀 MISSED RUNAWAY${runawaySuffix}</span>`;
      } else if (isTestingSupport) {
        statusBadge = `<span class="badge" style="background:#fef3c7; color:#92400e; border:1px solid #fde68a; font-weight:800;">⚠️ TESTING SUPPORT</span>`;
      } else if (isReclaimed) {
        statusBadge = `<span class="badge" style="background:#dcfce7; color:#15803d; border:1px solid #86efac; font-weight:800;">📈 RECLAIMED SUPPORT</span>`;
      } else if ((st === 'INVALIDATED' || st === 'STOP_BREACHED') && isActuallyStopped) {
        statusBadge = `<span class="badge invalid">🛑 STOP BREACHED</span>`;
      } else {
        statusBadge = `<span class="badge stalking">⏳ WAITING (${distStr ? distStr + ' to zone' : 'Active'})</span>`;
      }

      const verdict = String(t.verdict || (t.parsed_json && t.parsed_json.judge_verdict) || '').trim();
      const lane = (t.setup_lane && !['DEFAULT', 'None'].includes(t.setup_lane)) ? t.setup_lane : '';
      const vKey = this._radarDecisionKey(t);
      const vColor = { ENTER: '#059669', ARMED: '#0891b2', STALK: '#d97706', WATCH: '#d97706', HOLD: '#2563eb', TRIM: '#ea580c', SKIP: '#6b7280', OTHER: '#6b7280' }[vKey] || '#6b7280';
      const decisionBadge = verdict
        ? `<span class="pill" style="font-size:9.5px; font-weight:800; color:${vColor}; background:var(--bg-subtle); border:1px solid var(--border);" title="Research decision">${verdict}${lane ? ` · ${lane}` : ''}</span>`
        : '';

      // Action Directive Banner (What should I take action on)
      let actionHtml = '';
      if (st === 'IN_ZONE') {
        const optNote = t.options_actionable ? `Execute ${t.options_structure || 'spread'} at market, or set limit buy in zone.` : `Confirm limit order fill in $${Number(t.entry_zone_low || 0).toFixed(2)}-$${Number(t.entry_zone_high || 0).toFixed(2)} zone.`;
        actionHtml = `
          <div style="background:#ecfdf5; border:1px solid #a7f3d0; border-radius:6px; padding:7px 12px; margin-top:8px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
            <span style="color:#065f46; font-weight:700; font-size:12px;">🔥 TAKE ACTION: Spot is in buy zone! ${optNote}</span>
            <button class="btn" onclick="AppSwing.openPlanExecution('${t.ticker}', '${t.date}')" style="padding:4px 10px; font-size:11px; font-weight:700; background:#059669; color:#ffffff; border-color:#059669; cursor:pointer;" title="Open Trade Plan & Copilot Execution">⚡ Plan Execution</button>
          </div>
        `;
      } else if (st === 'IN_TRADE') {
        const pnlPct = (t.unrealized_pnl_pct !== undefined && t.unrealized_pnl_pct !== null) ? Number(t.unrealized_pnl_pct) : 0;
        const pnlColor = pnlPct >= 0 ? '#059669' : '#dc2626';
        const pnlStr = `<span style="font-family:'JetBrains Mono',monospace; font-weight:800; color:${pnlColor};">${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}%</span>`;
        actionHtml = `
          <div style="background:#eef2ff; border:1px solid #c7d2fe; border-radius:6px; padding:7px 12px; margin-top:8px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
            <span style="color:#3730a3; font-weight:700; font-size:12px;">💼 TAKE ACTION: Position Active (${pnlStr})! Stalking Target 1 ($${Number(t.target_1 || 0).toFixed(2)}). Hold and manage risk.</span>
            <button class="btn secondary" onclick="AppSwing.openPlanExecution('${t.ticker}', '${t.date}')" style="padding:3px 9px; font-size:11px; cursor:pointer;" title="Open Trade Plan & Copilot Execution">Manage Position</button>
          </div>
        `;
      } else if (st.includes('TARGET') || st === 'TARGET_HIT') {
        actionHtml = `
          <div style="background:#ecfeff; border:1px solid #a5f3fc; border-radius:6px; padding:7px 12px; margin-top:8px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
            <span style="color:#0e7490; font-weight:700; font-size:12px;">🎉 TAKE ACTION: Target 1 achieved! Trim 50% profits and trail stop to breakeven.</span>
            <button class="btn secondary" onclick="AppSwing.openPlanExecution('${t.ticker}', '${t.date}')" style="padding:3px 9px; font-size:11px; cursor:pointer;" title="Open Trade Plan to Manage Runner">Manage Runner</button>
          </div>
        `;
      } else if (st === 'MISSED_RUNAWAY') {
        actionHtml = `
          <div style="background:#fffbeb; border:1px solid #fde68a; border-radius:6px; padding:6px 12px; margin-top:8px; font-size:11.5px; color:#92400e;">
            <strong>⚠️ TAKE ACTION:</strong> Stock expanded to target without filling entry. <strong>DO NOT CHASE at market.</strong> Stand aside and wait for next base.
          </div>
        `;
      } else if (isTestingSupport) {
        actionHtml = `
          <div style="background:#fffbeb; border:1px solid #fde68a; border-radius:6px; padding:7px 12px; margin-top:8px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
            <span style="color:#92400e; font-weight:700; font-size:12px;">⚠️ TAKE ACTION: Structural floor probe. Spot ($${spot.toFixed(2)}) is testing support ($${invPrice.toFixed(2)}). Thesis invalidation requires Daily Close Below. Stand firm; do not panic sell intraday noise wicks.</span>
            <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}', 'plan')" style="padding:2px 8px; font-size:11px; cursor:pointer;" title="Inspect Support & Invalidation Rules">Inspect Floor</button>
          </div>
        `;
      } else if (isReclaimed) {
        actionHtml = `
          <div style="background:#ecfdf5; border:1px solid #a7f3d0; border-radius:6px; padding:7px 12px; margin-top:8px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;">
            <span style="color:#065f46; font-weight:700; font-size:12px;">📈 TAKE ACTION: Structural floor defended! Spot ($${spot.toFixed(2)}) dipped and rebounded above stop ($${invPrice.toFixed(2)}). Setup remains active—stalk entry or manage runner.</span>
            <button class="btn" onclick="AppSwing.openPlanExecution('${t.ticker}', '${t.date}')" style="padding:4px 10px; font-size:11px; font-weight:700; background:#059669; color:#ffffff; border-color:#059669; cursor:pointer;" title="Open Trade Plan & Copilot Execution">⚡ Plan Execution</button>
          </div>
        `;
      } else if ((st === 'INVALIDATED' || st === 'STOP_BREACHED') && isActuallyStopped) {
        actionHtml = `
          <div style="background:#fef2f2; border:1px solid #fecaca; border-radius:6px; padding:6px 12px; margin-top:8px; font-size:11.5px; color:#991b1b;">
            <strong>🛑 TAKE ACTION:</strong> Structural floor breached ($${invPrice.toFixed(2)}). Cancel resting limit orders. Trade thesis is invalidated.
          </div>
        `;
      } else {
        actionHtml = `
          <div style="background:var(--bg-subtle); border:1px solid var(--border); border-radius:6px; padding:6px 12px; margin-top:8px; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; font-size:11.5px; color:var(--text-muted);">
            <span><strong style="color:var(--text-main);">⏳ TAKE ACTION:</strong> Stalking entry zone. Keep resting GTC limit order active at $${Number(t.entry_zone_high || 0).toFixed(2)}. Do not chase.</span>
            <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}', 'plan')" style="padding:2px 8px; font-size:11px; cursor:pointer;" title="Inspect Suggested Levels & Plan">Inspect Levels</button>
          </div>
        `;
      }

      // Clean options summary
      let cleanOpt = (t.options_summary || '').replace(/[\u2010-\u2015\u2212]/g, '-').replace(/[\u2018\u2019]/g, "'").replace(/[\u201C\u201D]/g, '"').trim();
      if (!cleanOpt && t.options_structure && t.options_structure !== 'NONE') {
        cleanOpt = t.options_structure;
      }
      const optDisplay = cleanOpt || 'None suggested (Equity pullback plan only)';

      // Collapsible Trade Ideas Drawer HTML
      const ideasDrawerHtml = (isIdeasOpen && ideas.length > 0) ? `
        <div id="trade-ideas-drawer-${sym}" style="margin-top:10px; background:var(--bg-subtle); border:1px solid var(--border); border-radius:3px; padding:12px;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
            <div style="display:flex; align-items:center; gap:6px;">
              <span style="font-size:14px;">⚡</span>
              <strong style="font-family:'Outfit',sans-serif; font-size:12.5px; color:var(--text-main); letter-spacing:0.2px;">Tactical Trade Ideas for ${sym}</strong>
              <span class="pill" style="font-size:9.5px; padding:1px 5px; font-weight:700;">Entry Setup</span>
            </div>
            <button class="btn secondary" onclick="AppWatchlist.toggleTradeIdeas('${sym}')" style="padding:2px 7px; font-size:10px; font-family:var(--font-mono); font-weight:700; border-radius:2px;">✕ Close</button>
          </div>
          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:8px;">
            ${ideas.map(idea => `
              <div style="background:var(--bg-surface); border:1px solid var(--border); border-left:3px solid var(--cyan); border-radius:3px; padding:8px 10px; font-size:11.5px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:3px;">
                  <strong style="font-family:var(--font-sans); color:var(--blue); font-weight:800;">${idea.title}</strong>
                  <span class="pill" style="font-size:9px; padding:1px 4px; font-weight:700;">${idea.category}</span>
                </div>
                <div style="color:var(--text-main); line-height:1.35; margin-bottom:4px;">${idea.action}</div>
                ${(idea.metrics || idea.rationale) ? `<div style="font-family:'JetBrains Mono',monospace; font-size:10.5px; color:var(--cyan); margin-top:3px; font-weight:700;">${idea.metrics || idea.rationale}</div>` : ''}
              </div>
            `).join('')}
          </div>
        </div>
      ` : '';

      return `
        <div class="target-card" id="radar-card-${sym}" style="background:var(--bg-surface); border:1px solid var(--border); border-radius:3px; padding:12px 16px; margin-bottom:10px; box-shadow:var(--shadow-card);">
          <!-- Main Row: Left (Symbol, Time, Spot) | Center (TRADE SETUP) | Right (Status, Buttons) -->
          <div style="display:flex; align-items:center; justify-content:space-between; gap:14px;">
            
            <!-- Left: Ticker, Timestamp & Live Schwab Quote -->
            <div style="display:flex; align-items:center; gap:10px; min-width:230px; flex-shrink:0;">
              <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')" style="padding:4px 10px; font-size:12.5px; font-weight:800; color:var(--blue); border-color:#bfdbfe; background:#eff6ff;" title="Open ${t.ticker} Dossier">
                📑 $${t.ticker}
              </button>
              <span class="pill" style="font-size:10px; padding:2px 6px; font-weight:600;">${timeBadge}</span>
              <div style="display:flex; flex-direction:column; align-items:flex-start; gap:1px;">
                <div style="display:flex; align-items:center; gap:5px;">
                  <span id="radar-spot-${sym}" style="font-family:'JetBrains Mono',monospace; font-size:14px; color:var(--text-main); font-weight:800;">${spotStr}</span>
                  ${schwabPill}
                </div>
                ${chgStr}
              </div>
            </div>

            <!-- Center: Tactical Trade Setup (Options Play & Equity Plan) -->
            <div style="flex:1; min-width:0; display:flex; flex-direction:column; gap:3px; padding:0 12px; border-left:1px solid var(--border); border-right:1px solid var(--border);">
              <!-- Options Play -->
              <div style="display:flex; align-items:center; gap:6px; font-size:12px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
                <span style="color:var(--blue); font-weight:700; font-size:10.5px; text-transform:uppercase; letter-spacing:0.3px; flex-shrink:0;">Options Play:</span>
                <span style="font-family:'JetBrains Mono',monospace; color:var(--text-main); font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${optDisplay}">
                  ${optDisplay}
                </span>
                ${t.options_actionable ? '<span class="pill green" style="font-size:9.5px; padding:1px 5px; font-weight:800; flex-shrink:0;">ACTIONABLE</span>' : ''}
              </div>

              <!-- Equity Plan -->
              <div style="display:flex; align-items:center; gap:8px; font-size:11.5px; color:var(--text-muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
                <span style="font-weight:700; color:var(--text-muted); font-size:10.5px; text-transform:uppercase; flex-shrink:0;">Equity Plan:</span>
                <span>Limit: <strong style="color:var(--text-main); font-family:'JetBrains Mono',monospace;">$${Number(t.entry_zone_low || 0).toFixed(2)}–$${Number(t.entry_zone_high || 0).toFixed(2)}</strong></span>
                <span style="opacity:0.4;">•</span>
                <span>Stop: <strong style="color:var(--rose); font-family:'JetBrains Mono',monospace;">$${Number(t.tactical_stop || 0).toFixed(2)}</strong></span>
                <span style="opacity:0.4;">•</span>
                <span>T1: <strong style="color:var(--emerald); font-family:'JetBrains Mono',monospace;">$${Number(t.target_1 || 0).toFixed(2)}</strong></span>
                ${t.target_2 ? `<span style="opacity:0.4;">•</span><span>T2: <strong style="color:var(--blue); font-family:'JetBrains Mono',monospace;">$${Number(t.target_2).toFixed(2)}</strong></span>` : ''}
              </div>
            </div>

            <!-- Right: Status / Hit Outcome Badge & Quick Buttons -->
            <div style="display:flex; align-items:center; gap:6px; flex-shrink:0;">
              ${decisionBadge}
              ${statusBadge}
              ${t.user_taken ? `
                <button class="btn secondary" onclick="AppTrades.untakeTrade('${t.ticker}', ${t.id || t.row_id || 'null'})" style="padding:3px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; color:var(--emerald-light); background:rgba(16,185,129,0.15); border:1px solid rgba(16,185,129,0.5); cursor:pointer;" title="Personally logged fill (${t.quantity || 100} shs @ $${Number(t.fill_price || spot).toFixed(2)}). Click to untake.">💼 Taken ($${Number(t.fill_price || spot).toFixed(2)})</button>
              ` : `
                ${t.broker_held ? `<span class="pill cyan" style="font-size:10px; padding:2px 6px; font-weight:800;">🏦 Held</span>` : ''}
                ${(!t.broker_held && t.is_paper_open) ? `<span class="pill green" style="font-size:10px; padding:2px 6px; font-weight:800;">📄 Paper ($${Number(t.fill_price || spot).toFixed(2)})</span>` : ''}
                ${(!t.is_manage_holding && (st === 'STALKING' || st === 'IN_ZONE' || st === 'IN_TRADE')) ? `
                  <button class="btn secondary" onclick="AppTrades.promptTakeTrade('${t.ticker}', ${Number(t.entry_zone_high || t.entry_midpoint || spot)})" style="padding:3px 7px; font-size:10.5px; font-family:var(--font-mono); font-weight:700; color:#059669; background:#ecfdf5; border:1px solid #a7f3d0; cursor:pointer;" title="Mark as Filled in Broker / Take Trade">🎯 Take</button>
                ` : ''}
              `}
              ${ideas.length > 0 ? `
                <button class="btn secondary" onclick="AppWatchlist.toggleTradeIdeas('${sym}')" style="padding:3px 8px; font-size:11px; font-weight:700; color:#3730a3; background:#eef2ff; border-color:#c7d2fe;" title="Toggle Structured Trade Ideas">💡 Ideas (${ideas.length})</button>
              ` : ''}
              <button class="btn secondary" onclick="AppWatchlist.toggleInlineChart('${t.ticker}', '${t.date}')" style="padding:3px 9px; font-size:11.5px; font-weight:800; color:var(--blue); border-color:#bfdbfe; background:#eff6ff;" title="Open Live TradingView Chart for ${t.ticker}">📈 Live Chart</button>
              <button class="btn secondary" onclick="AppSwing.openPlanExecution('${t.ticker}', '${t.date}')" style="padding:3px 8px; font-size:11px; color:var(--blue); cursor:pointer;" title="Ask Copilot about ${t.ticker}">💬</button>
              <button class="btn secondary" onclick="AppSwing.openReportModal('${t.date}', '${t.ticker}')" style="padding:3px 8px; font-size:11px;" title="Open Full Dossier">📖</button>
              <button class="btn secondary" onclick="AppWatchlist.deleteTarget('${t.ticker}', '${t.date}')" style="padding:3px 6px; font-size:11px; background:#fef2f2; border:1px solid #fecaca; color:#b91c1c;" title="Untrack ${t.ticker}">🗑️</button>
            </div>

          </div>

          <!-- Bottom: Action Directive Banner -->
          ${actionHtml}

          <!-- Collapsible Structured Trade Ideas Drawer -->
          ${ideasDrawerHtml}

          <!-- Inline Expandable Live Interactive TradingView Chart Drawer -->
          <div id="inline-chart-${sym}" style="display:${isOpen ? 'block' : 'none'}; margin-top:10px; background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:12px;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; flex-wrap:wrap; gap:8px;">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:15px;">📈</span>
                <span style="font-family:'Outfit',sans-serif; font-size:13.5px; font-weight:800; color:var(--text-main);">${sym} Live Interactive TradingView Chart</span>
                <span class="pill green" style="font-size:9.5px; padding:1px 6px;">Live Real-Time Feed</span>
                <a href="https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=D" target="_blank" class="btn secondary" style="padding:2px 8px; font-size:11px; font-weight:700; color:var(--blue); text-decoration:none; display:inline-flex; align-items:center; gap:4px;" title="Open in your logged-in TradingView session with the Rev - Enhanced v2 layout (All Indicators)">
                  🚀 Personal Layout (All Indicators) ↗
                </a>
              </div>
              <div style="display:flex; align-items:center; gap:6px;">
                <!-- Timeframe Pills -->
                <div style="display:flex; align-items:center; gap:2px; background:var(--bg-surface); padding:2px; border:1px solid var(--border); border-radius:6px;">
                  <button class="btn secondary" id="tv-btn-d-${sym}" onclick="AppWatchlist.setTvInterval('${sym}', 'D')" style="padding:2px 7px; font-size:10.5px; font-weight:700;">1D</button>
                  <button class="btn secondary" id="tv-btn-60-${sym}" onclick="AppWatchlist.setTvInterval('${sym}', '60')" style="padding:2px 7px; font-size:10.5px; font-weight:700;">1H</button>
                  <button class="btn secondary" id="tv-btn-15-${sym}" onclick="AppWatchlist.setTvInterval('${sym}', '15')" style="padding:2px 7px; font-size:10.5px; font-weight:700;">15m</button>
                  <button class="btn secondary" id="tv-btn-5-${sym}" onclick="AppWatchlist.setTvInterval('${sym}', '5')" style="padding:2px 7px; font-size:10.5px; font-weight:700;">5m</button>
                  <button class="btn secondary" id="tv-btn-w-${sym}" onclick="AppWatchlist.setTvInterval('${sym}', 'W')" style="padding:2px 7px; font-size:10.5px; font-weight:700;">1W</button>
                </div>
                <button class="btn secondary" onclick="AppWatchlist.toggleStaticSnapshot('${sym}')" style="padding:2px 8px; font-size:10.5px;" title="Toggle between Live TV Chart and Historical Scraped Snapshot">📸 Scraped Snapshot</button>
                <button class="btn secondary" onclick="AppWatchlist.closeInlineChart('${sym}')" style="padding:2px 8px; font-size:10.5px; font-weight:700;">✕ Close</button>
              </div>
            </div>

            <!-- Live TradingView Frame -->
            <div id="inline-tv-wrap-${sym}" style="display:${isSnap ? 'none' : 'block'}; height:480px; width:100%; border-radius:6px; overflow:hidden; border:1px solid var(--border); background:var(--bg-surface);">
              <iframe id="inline-tv-frame-${sym}" style="width:100%; height:100%; border:none;" src="${tvSrc}"></iframe>
            </div>

            <!-- Scraped Snapshot View (Hidden by default, toggleable) -->
            <div id="inline-snapshot-wrap-${sym}" style="display:${isSnap ? 'block' : 'none'}; text-align:center; min-height:220px; background:var(--bg-surface); border-radius:6px; overflow:hidden; border:1px solid var(--border); padding:10px;">
              <div style="margin-bottom:8px; font-size:11.5px; color:var(--text-muted); display:flex; justify-content:space-between; align-items:center;">
                <span>Historical Scraped Chart Snapshot (Date: ${t.date})</span>
                <div style="display:flex; gap:4px;">
                  <button class="btn secondary" onclick="AppWatchlist.setInlineChartType('${sym}', '${t.date}', 'zoom')" style="padding:2px 6px; font-size:10px;">90d Zoom</button>
                  <button class="btn secondary" onclick="AppWatchlist.setInlineChartType('${sym}', '${t.date}', 'plain')" style="padding:2px 6px; font-size:10px;">Plain</button>
                </div>
              </div>
              <img id="inline-chart-img-${sym}" src="/api/charts/latest/${sym}/zoom" style="max-width:100%; max-height:450px; object-fit:contain; border-radius:6px; cursor:pointer;" alt="${sym} Chart" onclick="AppWatchlist.openChartFullscreen('${sym}', '${t.date}')" title="Click to view full screen" />
            </div>
          </div>
        </div>
      `;
    }).join('');

    this._currentVisibleTargets = topTargets;

    radarEl.innerHTML = `
      <div style="display:flex; flex-direction:column; gap:10px;">
        
        <!-- Multi-Chart Battle Station Toolbar -->
        <div style="display:flex; justify-content:space-between; align-items:center; background:var(--bg-subtle); border:1px solid var(--border); border-radius:8px; padding:8px 14px; margin-bottom:2px; flex-wrap:wrap; gap:8px;">
          <div style="display:flex; align-items:center; gap:8px;">
            <span style="font-size:14px;">🖥️</span>
            <span style="font-size:12.5px; font-weight:800; color:var(--text-main);">Live Multi-Chart Desk:</span>
            <span style="font-size:11.5px; color:var(--text-muted);">${topTargets.length} active research candidates ready on tape</span>
          </div>
          <div style="display:flex; align-items:center; gap:8px;">
            <button class="btn secondary" onclick="AppWatchlist.expandAllCharts()" style="padding:4px 12px; font-size:11.5px; font-weight:800; color:var(--blue); border-color:#bfdbfe; background:#eff6ff;" title="Open all ${topTargets.length} Live TradingView Charts on one screen simultaneously">
              📈 Open All (${topTargets.length}) Live Charts
            </button>
            <button class="btn secondary" onclick="AppWatchlist.collapseAllCharts()" style="padding:4px 10px; font-size:11.5px; font-weight:700;" title="Collapse all open charts">
              📉 Collapse All
            </button>
          </div>
        </div>

        ${cardsHtml}

        <div style="display:flex; align-items:center; justify-content:space-between; margin-top:8px; flex-wrap:wrap; gap:8px;">
          <span style="font-size:12px; color:var(--text-muted);">Displaying top ${topTargets.length} of ${targets.length} research targets (Sorted: <strong>${this._radarSort === 'research_time' ? 'Deep Research Execution Time' : this._radarSort}</strong>)</span>
          <button class="btn" onclick="App.switchDesk('watchlist')" style="font-size:12px; padding:6px 14px;">
            📊 View Full Watchlist & Historical Table (${allTargets.length} Targets) ↗
          </button>
        </div>
      </div>
    `;

  },

  _lightboxTicker: null,
  _lightboxDate: null,
  _lightboxType: 'zoom',
  _inlineTvIntervals: {},
  _currentVisibleTargets: [],

  expandAllCharts() {
    const targets = this._currentVisibleTargets || [];
    targets.forEach(t => {
      const sym = (t.ticker || '').toUpperCase();
      this._activeOpenCharts.add(sym);
      const el = document.getElementById(`inline-chart-${sym}`);
      if (el) {
        el.style.display = 'block';
        const frame = document.getElementById(`inline-tv-frame-${sym}`);
        if (frame && (!frame.src || frame.src.includes('about:blank'))) {
          const interval = this._inlineTvIntervals[sym] || 'D';
          const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
          frame.src = `https://s.tradingview.com/widgetembed/?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(interval)}&hidesidetoolbar=0&symboledit=1&saveimage=1&toolbarbg=f1f3f6&studies=%5B%5D&theme=${theme}&style=1&timezone=America%2FNew_York`;
        }
      }
    });
  },

  collapseAllCharts() {
    this._activeOpenCharts.clear();
    const targets = this._currentVisibleTargets || [];
    targets.forEach(t => {
      const sym = (t.ticker || '').toUpperCase();
      const el = document.getElementById(`inline-chart-${sym}`);
      if (el) el.style.display = 'none';
    });
  },

  closeInlineChart(ticker) {
    const sym = ticker.toUpperCase();
    this._activeOpenCharts.delete(sym);
    const el = document.getElementById(`inline-chart-${sym}`);
    if (el) el.style.display = 'none';
  },

  toggleInlineChart(ticker, date) {
    const sym = ticker.toUpperCase();
    const el = document.getElementById(`inline-chart-${sym}`);
    if (!el) return;
    const isHidden = el.style.display === 'none' || !el.style.display;

    if (isHidden) {
      this._activeOpenCharts.add(sym);
      el.style.display = 'block';
      const frame = document.getElementById(`inline-tv-frame-${sym}`);
      if (frame && (!frame.src || frame.src.includes('about:blank'))) {
        const interval = this._inlineTvIntervals[sym] || 'D';
        const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
        frame.src = `https://s.tradingview.com/widgetembed/?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(interval)}&hidesidetoolbar=0&symboledit=1&saveimage=1&toolbarbg=f1f3f6&studies=%5B%5D&theme=${theme}&style=1&timezone=America%2FNew_York`;
      }
    } else {
      this._activeOpenCharts.delete(sym);
      el.style.display = 'none';
    }
  },

  setTvInterval(ticker, interval) {
    const sym = ticker.toUpperCase();
    this._inlineTvIntervals[sym] = interval;
    const frame = document.getElementById(`inline-tv-frame-${sym}`);
    if (frame) {
      const theme = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
      frame.src = `https://s.tradingview.com/widgetembed/?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(interval)}&hidesidetoolbar=0&symboledit=1&saveimage=1&toolbarbg=f1f3f6&studies=%5B%5D&theme=${theme}&style=1&timezone=America%2FNew_York`;
    }
  },

  toggleStaticSnapshot(ticker) {
    const sym = ticker.toUpperCase();
    const tvWrap = document.getElementById(`inline-tv-wrap-${sym}`);
    const snapWrap = document.getElementById(`inline-snapshot-wrap-${sym}`);
    if (!tvWrap || !snapWrap) return;
    const isTvVisible = tvWrap.style.display !== 'none';
    tvWrap.style.display = isTvVisible ? 'none' : 'block';
    snapWrap.style.display = isTvVisible ? 'block' : 'none';
    if (isTvVisible) {
      this._activeSnapshotToggles.add(sym);
    } else {
      this._activeSnapshotToggles.delete(sym);
    }
  },

  setInlineChartType(ticker, date, type) {
    const sym = ticker.toUpperCase();
    const img = document.getElementById(`inline-chart-img-${sym}`);
    if (img) {
      img.src = `/api/charts/latest/${encodeURIComponent(sym)}/${type}?t=${Date.now()}`;
    }
  },

  openChartFullscreen(ticker, date) {
    const sym = ticker || this._activeChartTicker || 'TICKER';
    const d = date || this._activeChartDate || '';
    const modal = document.getElementById('chart-lightbox-modal');
    const title = document.getElementById('lightbox-chart-title');
    const badge = document.getElementById('lightbox-chart-badge');
    const img = document.getElementById('lightbox-chart-img');

    if (modal && img) {
      this._lightboxTicker = sym;
      this._lightboxDate = d;
      if (title) title.textContent = `$${sym} TradingView Technical Chart (${d || 'Latest'})`;
      if (badge) badge.textContent = (this._activeChartType === 'zoom' ? '90-Day Zoom' : this._activeChartType.toUpperCase());
      img.src = `/api/charts/latest/${encodeURIComponent(sym)}/${this._activeChartType || 'zoom'}?t=${Date.now()}`;
      modal.style.display = 'flex';
    }
  },

  closeChartFullscreen() {
    const modal = document.getElementById('chart-lightbox-modal');
    if (modal) modal.style.display = 'none';
  },

  setLightboxType(type) {
    this._activeChartType = type;
    const sym = this._lightboxTicker || this._activeChartTicker;
    const img = document.getElementById('lightbox-chart-img');
    const badge = document.getElementById('lightbox-chart-badge');
    if (img && sym) {
      img.src = `/api/charts/latest/${encodeURIComponent(sym)}/${type}?t=${Date.now()}`;
    }
    if (badge) {
      badge.textContent = type === 'zoom' ? '90-Day Zoom' : type.toUpperCase();
    }
    ['zoom', 'plain', 'full'].forEach(t => {
      const btn = document.getElementById(`lightbox-btn-${t}`);
      if (btn) {
        if (t === type) {
          btn.style.color = 'var(--cyan-glow)';
          btn.style.borderColor = 'var(--cyan-glow)';
          btn.style.fontWeight = '800';
        } else {
          btn.style.color = '';
          btn.style.borderColor = '';
          btn.style.fontWeight = 'normal';
        }
      }
    });
  },

  async deleteTarget(ticker, date) {
    if (!ticker) return;
    const confirmMsg = `Untrack and remove ${ticker} (${date || 'all dates'}) from active Watchlist & Live Alerts?`;
    if (!confirm(confirmMsg)) return;

    try {
      const res = await window.AppApi.deleteWatchTarget(ticker, date);
      if (window.AppStatus) {
        window.AppStatus.showToast(`🗑️ Untracked and removed ${ticker} from Watchlist`);
      }

      // Automatically close modal if currently viewing this ticker
      if (window.AppState && window.AppState.currentReportData && window.AppState.currentReportData.ticker === ticker) {
        if (window.AppSwing && window.AppSwing.closeReportModal) {
          window.AppSwing.closeReportModal();
        }
      }

      await this.loadWatchlist();
    } catch (e) {
      alert(`Failed to untrack ${ticker}: ${e.message}`);
    }
  },

  async updateTargetStatus(ticker, newStatus, rowId = null) {
    if (!ticker && !rowId) return;
    try {
      const userTaken = (newStatus === 'IN_TRADE') ? 1 : 0;
      const res = await fetch('/api/watch-targets/status', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ticker, status: newStatus, id: rowId, row_id: rowId, user_taken: userTaken }),
      });
      const data = await res.json();
      if (res.ok && data.status === 'ok') {
        if (window.AppStatus && window.AppStatus.showToast) {
          window.AppStatus.showToast(`⚡ ${ticker || 'Target'} status updated to ${newStatus}`);
        }
        await this.loadWatchlist();
      } else {
        alert(data.detail || data.error || 'Failed updating status');
      }
    } catch (e) {
      console.error('Error updating target status:', e);
    }
  },

  // =========================================================================
  // ON-DEMAND SUGGESTED TRADES AUDIT & PERFORMANCE TRAIL MODAL
  // =========================================================================
  _auditPage: 1,
  _auditPageSize: 25,
  _auditWindow: 100,
  _activeAuditTab: 'ALL',
  _groupByThesis: true,
  _auditSort: 'filled_first',
  _auditReqSeq: 0,
  _auditSearchQuery: '',
  _auditSearchTimer: null,

  async openAuditModal() {
    const modal = document.getElementById('modal-watchlist-audit');
    if (!modal) return;
    modal.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    await this.loadAuditData();
  },

  closeAuditModal() {
    const modal = document.getElementById('modal-watchlist-audit');
    if (modal) modal.style.display = 'none';
    document.body.style.overflow = '';
  },

  async loadAuditSummaryOnly() {
    try {
      if (!this._auditData) {
        this._auditData = await window.AppApi.getTradesAudit({ window: this._auditWindow, page: 1, page_size: 1 });
      }
      this.updateAuditToolbarBadge();
      this.renderPerformanceStrip(this._allTargets || []);
    } catch (e) {
      // Quiet fail on background sync
    }
  },

  async loadAuditData(forceEvaluate = false) {
    const seq = ++this._auditReqSeq;
    try {
      const params = {
        tab: this._activeAuditTab || 'ALL',
        search: this._auditSearchQuery || '',
        page: this._auditPage || 1,
        page_size: this._auditPageSize || 10,
        window: (this._auditWindow !== undefined) ? this._auditWindow : 100,
        primary_only: Boolean(this._groupByThesis),
        sort: this._auditSort || 'filled_first',
      };

      let res;
      if (forceEvaluate) {
        await window.AppApi.evaluateTradesAudit(params.window);
        res = await window.AppApi.getTradesAudit(params);
      } else {
        res = await window.AppApi.getTradesAudit(params);
      }
      if (seq !== this._auditReqSeq) return; // Discard stale out-of-order response
      this._auditData = res;
      this.renderAuditModal();
      this.updateAuditToolbarBadge();
    } catch (err) {
      console.error('Failed to load trades audit data:', err);
    }
  },

  updateAuditToolbarBadge() {
    const badge = document.getElementById('audit-pill-badge');
    if (!badge || !this._auditData || !this._auditData.summary) return;
    const s = this._auditData.summary;
    const net = Number(s.net_profit || 0);
    const sign = net >= 0 ? '+' : '-';
    const wr = s.resolved_win_rate !== undefined ? `${s.resolved_win_rate}% WR` : '';
    const winLabel = (s.window && s.window > 0) ? `Last ${s.window}` : 'All';
    // The index test, not the raw R: a -2% book in a -8% tape is winning.
    const alpha = s.mean_alpha_vs_spy_pct;
    const alphaTxt = (alpha === null || alpha === undefined) ? '' :
      ` · ${Number(alpha) >= 0 ? '+' : ''}${Number(alpha).toFixed(2)}% vs SPY${s.beat_spy_pct !== null && s.beat_spy_pct !== undefined ? ` (${s.beat_spy_pct}% beat)` : ''}`;
    badge.innerText = `${sign}${Math.abs(net).toFixed(2)}R (${wr})${alphaTxt} . ${winLabel}`;
    badge.className = (net >= 0 || (alpha !== null && alpha !== undefined && Number(alpha) >= 0)) ? 'pill green' : 'pill red';
  },

  async triggerAuditEvaluation() {
    const spinner = document.getElementById('re-evaluate-spinner');
    const icon = document.getElementById('re-evaluate-icon');
    const btn = document.getElementById('btn-re-evaluate-audit');
    if (spinner) spinner.style.display = 'inline-block';
    if (icon) icon.style.display = 'none';
    if (btn) btn.disabled = true;

    try {
      await this.loadAuditData(true);
      this._benchData = null;
      this.loadBenchmarkChart('modal-audit-bench-chart');
      if (window.AppStatus && window.AppStatus.showToast) {
        window.AppStatus.showToast('✅ Evaluated realtime quotes for active setups on demand without API overload.');
      }
    } catch (e) {
      console.error(e);
      if (window.AppStatus && window.AppStatus.showToast) {
        window.AppStatus.showToast('❌ Error evaluating suggested trades: ' + e.message);
      }
    } finally {
      if (spinner) spinner.style.display = 'none';
      if (icon) icon.style.display = 'inline-block';
      if (btn) btn.disabled = false;
    }
  },

  setAuditTab(tab) {
    this._activeAuditTab = tab;
    this._auditPage = 1;
    if (tab === 'IN_PROFIT' || tab === 'WON') this._auditSort = 'r_desc';
    else if (tab === 'IN_LOSS' || tab === 'STOPPED') this._auditSort = 'r_asc';
    else if (this._auditSort === 'r_desc' || this._auditSort === 'r_asc') this._auditSort = 'filled_first';
    const sortEl = document.getElementById('select-audit-sort');
    if (sortEl) sortEl.value = this._auditSort;
    const bookMap = { ALL: 'barbell_70_30', DR_APPROVED: 'dr_approved', MECH_SCAN: 'picks_hold', OPTIONS: 'options_r', SHORT: 'shorts_r', SHARES: 'gated_r' };
    if (bookMap[tab]) {
      this._pendingBenchBook = bookMap[tab];
      if (this._benchData && this._benchData.books && this._benchData.books[bookMap[tab]]) {
        this._benchBook = bookMap[tab];
        this._pendingBenchBook = null;
        this.renderBenchmarkChart('modal-audit-bench-chart');
      }
    }
    const container = document.getElementById('audit-modal-filter-tabs');
    if (container) {
      container.querySelectorAll('button').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.auditTab === tab);
      });
    }
    this.loadAuditData();
  },

  setAuditSearch(q) {
    if (this._auditSearchTimer) clearTimeout(this._auditSearchTimer);
    this._auditSearchTimer = setTimeout(() => {
      this._auditSearchQuery = (q || '').trim();
      this._auditPage = 1;
      this.loadAuditData();
    }, 250);
  },

  setAuditPage(page) {
    if (!this._auditData || !this._auditData.pagination) return;
    const p = this._auditData.pagination;
    if (page === 'last') {
      this._auditPage = p.total_pages || 1;
    } else {
      this._auditPage = Math.max(1, Math.min(p.total_pages || 1, parseInt(page, 10) || 1));
    }
    this.loadAuditData();
  },

  prevAuditPage() {
    if (this._auditPage > 1) {
      this._auditPage--;
      this.loadAuditData();
    }
  },

  nextAuditPage() {
    const totalPages = this._auditData?.pagination?.total_pages || 1;
    if (this._auditPage < totalPages) {
      this._auditPage++;
      this.loadAuditData();
    }
  },

  setAuditPageSize(size) {
    this._auditPageSize = parseInt(size, 10) || 10;
    this._auditPage = 1;
    this.loadAuditData();
  },

  setAuditWindow(win) {
    this._auditWindow = parseInt(win, 10);
    this._auditPage = 1;
    this.loadAuditData();
  },

  renderAuditModal() {
    if (!this._auditData) return;
    const s = this._auditData.summary || {};
    const tc = this._auditData.tab_counts || {};
    const p = this._auditData.pagination || {};
    const trades = this._auditData.trades || [];

    // Ensure modal body & table container never collapse to 1 row across all 10 HTML templates,
    // and ensure Layered / Shadow Short tabs + per-vehicle KPI strip exist everywhere.
    const modalBox = document.querySelector('#modal-watchlist-audit .modal-content');
    if (modalBox) modalBox.style.maxHeight = '95vh';
    const modalBody = document.getElementById('watchlist-audit-modal-body');
    if (modalBody) { modalBody.style.padding = '8px 14px'; modalBody.style.gap = '8px'; }
    const tblBox = document.getElementById('audit-table-container');
    if (tblBox) { tblBox.style.flexShrink = '0'; tblBox.style.minHeight = '340px'; }
    const winSel = document.getElementById('select-audit-window');
    if (winSel && String(this._auditWindow) !== winSel.value) winSel.value = String(this._auditWindow);
    const mBodyEl = document.getElementById('watchlist-audit-modal-body');
    if (mBodyEl) {
      mBodyEl.style.padding = '12px 18px';
      mBodyEl.style.gap = '10px';
    }
    const kpiStrip = document.getElementById('modal-audit-kpi-strip');
    if (kpiStrip && !document.getElementById('modal-audit-vehicle-kpis')) {
      const vk = document.createElement('div');
      vk.id = 'modal-audit-vehicle-kpis';
      vk.style.cssText = 'display:flex; gap:8px; flex-wrap:wrap; margin:0;';
      kpiStrip.parentNode.insertBefore(vk, kpiStrip.nextSibling);
    }
    if (kpiStrip && !document.getElementById('modal-audit-bench-chart')) {
      const bc = document.createElement('div');
      bc.id = 'modal-audit-bench-chart';
      const anchor = document.getElementById('modal-audit-vehicle-kpis') || kpiStrip;
      anchor.parentNode.insertBefore(bc, anchor.nextSibling);
    }
    this.loadBenchmarkChart('modal-audit-bench-chart');
    const tabsRow = document.getElementById('audit-modal-filter-tabs');
    if (tabsRow && !tabsRow.querySelector('[data-audit-tab="LAYERED"]')) {
      const sharesBtn = tabsRow.querySelector('[data-audit-tab="SHARES"]');
      const htmlAdd = `<button class="tab-pill-btn" data-audit-tab="IN_PROFIT" onclick="AppWatchlist.setAuditTab('IN_PROFIT')" title="All filled trades currently or closed in profit (+R), sorted highest R first">🟢 In Profit <span class="pill green" id="audit-tab-count-in-profit">0</span></button>` +
                      `<button class="tab-pill-btn" data-audit-tab="IN_LOSS" onclick="AppWatchlist.setAuditTab('IN_LOSS')" title="All filled trades currently or closed in loss (-R), sorted worst loss first">🔴 In Loss <span class="pill red" id="audit-tab-count-in-loss">0</span></button>` +
                      `<button class="tab-pill-btn" data-audit-tab="DR_APPROVED" onclick="AppWatchlist.setAuditTab('DR_APPROVED')" title="Pure Deep Research ENTER / ARMED + Short dossiers">🔬 DR Approved <span class="pill green" id="audit-tab-count-dr-approved">0</span></button>` +
                      `<button class="tab-pill-btn" data-audit-tab="LAYERED" onclick="AppWatchlist.setAuditTab('LAYERED')">🪜 Layered <span class="pill blue" id="audit-tab-count-layered">0</span></button>` +
                      `<button class="tab-pill-btn" data-audit-tab="SHORT" onclick="AppWatchlist.setAuditTab('SHORT')" title="Short setups (short equity / bear put spreads)">🐻 Shorts <span class="pill red" id="audit-tab-count-short">0</span></button>` +
                      `<button class="tab-pill-btn" data-audit-tab="DR_STALK" onclick="AppWatchlist.setAuditTab('DR_STALK')" title="Deep Research conditional STALK / WATCH shelves (not auto-entered)">👀 DR Stalk <span class="pill amber" id="audit-tab-count-dr-stalk">0</span></button>` +
                      `<button class="tab-pill-btn" data-audit-tab="MECH_SCAN" onclick="AppWatchlist.setAuditTab('MECH_SCAN')" title="Unresearched mechanical RSI2 / Rule scans (quarantined from Deep Research KPI)">🤖 Mech Scans <span class="pill" id="audit-tab-count-mech-scan">0</span></button>` +
                      `<button class="tab-pill-btn" data-audit-tab="SHADOW" onclick="AppWatchlist.setAuditTab('SHADOW')" title="Gate-rejected &amp; CASH_SKIP rows">👻 Shadow <span class="pill" id="audit-tab-count-shadow">0</span></button>`;
      if (sharesBtn) sharesBtn.insertAdjacentHTML('afterend', htmlAdd);
    }
    if (tabsRow) {
      tabsRow.style.gap = '5px';
      tabsRow.querySelectorAll('button').forEach(btn => {
        btn.style.padding = '4px 8px';
        btn.style.fontSize = '10.5px';
        btn.classList.toggle('active', btn.dataset.auditTab === this._activeAuditTab);
      });
    }
    const searchInp = document.getElementById('audit-search-input');
    if (searchInp && !document.getElementById('btn-audit-group-thesis')) {
      const searchBox = searchInp.parentNode;
      searchBox.style.minWidth = '210px';
      searchBox.insertAdjacentHTML('afterend',
        `<div style="display:inline-flex; align-items:center; gap:6px;">` +
        `<select id="select-audit-sort" onchange="AppWatchlist._auditSort=this.value; AppWatchlist._auditPage=1; AppWatchlist.loadAuditData();" style="width:auto; font-size:10.5px; font-weight:700; padding:4px 8px; border-radius:6px; border:1px solid var(--border); background:var(--bg-surface); color:var(--text-main); cursor:pointer;">` +
        `<option value="filled_first">Sort: Filled &amp; Newest First</option>` +
        `<option value="r_desc">Sort: 🟢 Best +R First</option>` +
        `<option value="r_asc">Sort: 🔴 Worst -R First</option>` +
        `<option value="pnl_desc">Sort: 💰 Best $ P&amp;L</option>` +
        `<option value="date_desc">Sort: Newest (incl. Waiting)</option>` +
        `</select>` +
        `<button id="btn-audit-group-thesis" onclick="AppWatchlist._groupByThesis=!AppWatchlist._groupByThesis; AppWatchlist._auditPage=1; AppWatchlist.loadAuditData();" class="pill" title="Toggle between 1 primary row per thesis vs expanding every Shares / Layered / Options leg" style="cursor:pointer; white-space:nowrap; font-size:10.5px; font-weight:800; padding:5px 10px; border:1px solid var(--border);"></button>` +
        `</div>`
      );
    }
    const grpBtn = document.getElementById('btn-audit-group-thesis');
    if (grpBtn) {
      grpBtn.textContent = this._groupByThesis ? '☑️ 1 Row / Thesis' : '📚 All Legs';
      grpBtn.style.background = this._groupByThesis ? 'rgba(16,185,129,0.12)' : 'var(--bg-subtle)';
      grpBtn.style.color = this._groupByThesis ? '#10b981' : 'var(--text-muted)';
    }

    // 1. Update Evaluation Timestamp
    const timeEl = document.getElementById('modal-audit-evaluated-time');
    if (timeEl && s.last_evaluated_at) {
      const dt = new Date(s.last_evaluated_at);
      timeEl.innerText = isNaN(dt.getTime()) ? s.last_evaluated_at : dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) + ' ' + dt.toLocaleDateString();
    }

    // 2. Render 5 KPI Cards in Modal (Calculated on the Last 100 Trades Window by default)
    this.renderAuditKpis(s);

    // 3. Update Audit Tab Badges
    const setAuditBadge = (id, count) => {
      const el = document.getElementById(id);
      if (el) el.innerText = (count !== undefined) ? count : 0;
    };
    setAuditBadge('audit-tab-count-all', tc.all);
    setAuditBadge('audit-tab-count-options', tc.options);
    setAuditBadge('audit-tab-count-shares', tc.shares);
    setAuditBadge('audit-tab-count-in-profit', tc.in_profit);
    setAuditBadge('audit-tab-count-in-loss', tc.in_loss);
    setAuditBadge('audit-tab-count-dr-approved', tc.dr_approved);
    setAuditBadge('audit-tab-count-layered', tc.layered);
    setAuditBadge('audit-tab-count-short', tc.short);
    setAuditBadge('audit-tab-count-dr-stalk', tc.dr_stalk);
    setAuditBadge('audit-tab-count-mech-scan', tc.mech_scan);
    setAuditBadge('audit-tab-count-shadow', tc.shadow);
    setAuditBadge('audit-tab-count-won', tc.won);
    setAuditBadge('audit-tab-count-stopped', tc.stopped);
    setAuditBadge('audit-tab-count-active', tc.active);
    setAuditBadge('audit-tab-count-stalking', tc.stalking);
    setAuditBadge('audit-tab-count-income', tc.income);
    setAuditBadge('audit-tab-count-invalid', tc.invalid);
    this.renderVehicleKpis(this._auditData.by_vehicle || {}, this._auditData.by_pattern || {});

    // 4. Update Pagination Bar
    this.renderAuditPagination(p);

    // 5. Render Table Rows (Only current page rows)
    this.renderAuditTableOnly(trades);
  },

  renderAuditPagination(p) {
    const rangeEl = document.getElementById('audit-pagination-range');
    const curEl = document.getElementById('audit-current-page');
    const totEl = document.getElementById('audit-total-pages');
    const btnFirst = document.getElementById('btn-audit-page-first');
    const btnPrev = document.getElementById('btn-audit-page-prev');
    const btnNext = document.getElementById('btn-audit-page-next');
    const btnLast = document.getElementById('btn-audit-page-last');

    if (rangeEl) {
      if (!p || p.total_items === 0) {
        rangeEl.innerText = 'No trades found';
      } else {
        const winTxt = (p.window && p.window > 0) ? ` (in last ${p.window} trades)` : '';
        rangeEl.innerText = `Showing ${p.start_index}–${p.end_index} of ${p.total_items} Trades${winTxt}`;
      }
    }

    if (curEl) curEl.innerText = p.page || 1;
    if (totEl) totEl.innerText = p.total_pages || 1;

    if (btnFirst) btnFirst.disabled = !p.has_prev;
    if (btnPrev) btnPrev.disabled = !p.has_prev;
    if (btnNext) btnNext.disabled = !p.has_next;
    if (btnLast) btnLast.disabled = !p.has_next;

    const selectSize = document.getElementById('select-audit-pagesize');
    if (selectSize && String(p.page_size) !== selectSize.value) {
      selectSize.value = String(p.page_size || 10);
    }
  },

  renderVehicleKpis(byVehicle, byPattern = {}) {
    // Compact single-line inline pill bar for Vehicles + Patterns (saves ~140px of vertical height so trades stay visible)
    const el = document.getElementById('modal-audit-vehicle-kpis');
    if (!el) return;
    const order = ['SHARES', 'DIRECTIONAL_OPTIONS', 'LAYERED', 'INCOME', 'SHORT'];
    const label = { SHARES: '📈 Shares', LAYERED: '🪜 Layered', DIRECTIONAL_OPTIONS: '⚡ Options',
                    INCOME: '💵 Income', SHORT: '🐻 Shorts' };
    const tabFor = { SHARES: 'SHARES', LAYERED: 'LAYERED', DIRECTIONAL_OPTIONS: 'OPTIONS', INCOME: 'INCOME', SHORT: 'SHORT' };
    const vChips = order.filter((k) => byVehicle[k]).map((k) => {
      const v = byVehicle[k];
      const nr = Number(v.net_r || 0);
      const col = nr >= 0 ? '#10b981' : '#f43f5e';
      return `<button onclick="AppWatchlist.setAuditTab('${tabFor[k]}')" title="${v.count} rows · ${Number(v.win_rate_pct || 0).toFixed(0)}% win · $${Number(v.net_dollar || 0).toFixed(0)}" style="cursor:pointer; display:inline-flex; align-items:center; gap:5px; padding:3px 9px; border-radius:999px; background:var(--bg-subtle); border:1px solid var(--border); font-size:11px;">
        <span style="font-weight:700; color:var(--text-main);">${label[k] || k}</span>
        <span style="font-weight:800; font-family:var(--font-mono); color:${col};">${nr >= 0 ? '+' : ''}${nr.toFixed(2)}R</span>
        <span style="font-size:10px; color:var(--text-muted);">(${v.count})</span>
      </button>`;
    });

    const patMeta = {
      RSI2: '📉 RSI2',
      RR_SETUP: '⚖️ Zone R:R',
      RR_SETUP_STRONG: '⚖️ Strong R:R',
      OVERSOLD: '🩸 Oversold',
      EARNINGS_DRIFT: '📣 PEAD',
      CODE20: '🔄 Code20',
      COIL: '🌀 Coil',
      DEEP_DISCRETIONARY: '🔬 Deep Plan',
      SHORT_CEILING: '🐻 Short',
    };
    const patChips = Object.entries(byPattern || {}).sort((a, b) => (b[1].count || 0) - (a[1].count || 0)).map(([k, p]) => {
      const nr = Number(p.net_r || 0);
      const col = nr >= 0 ? '#10b981' : '#f43f5e';
      return `<button onclick="const inp=document.getElementById('audit-search-input'); if(inp) inp.value='${k}'; AppWatchlist.setAuditSearch('${k}');" title="${p.count} setups · ${p.won}W/${p.lost}L (${p.active} open) — click to filter" style="cursor:pointer; display:inline-flex; align-items:center; gap:5px; padding:3px 8px; border-radius:999px; background:var(--bg-surface); border:1px solid var(--border); font-size:10.5px;">
        <span style="font-weight:800; color:var(--cyan);">${patMeta[k] || k}</span>
        <span style="font-weight:800; font-family:var(--font-mono); color:${col};">${nr >= 0 ? '+' : ''}${nr.toFixed(2)}R</span>
        <span style="font-size:9.5px; color:var(--text-muted);">${p.won}W/${p.lost}L</span>
      </button>`;
    });

    el.style.cssText = 'display:flex; align-items:center; gap:6px; flex-wrap:wrap; margin:0;';
    el.innerHTML = vChips.join('') + (patChips.length ? `<span style="color:var(--border); padding:0 2px;">|</span><span style="font-size:10px; font-weight:800; color:var(--text-muted);">PATTERNS:</span>` + patChips.join('') : '');
  },

  _benchData: null,
  _benchBook: 'barbell_70_30',
  _benchCompareBook: null, // optional 2nd research book overlaid as dashed emerald line
  _benchIndexes: { SPY: true, QQQ: true, IWM: true, DIA: true },
  _benchView: 'cum',       // 'cum' | 'daily' | 'monthly' | 'alpha'
  _benchRange: 'ALL',      // '1W' | '2W' | '1M' | '3M' | 'ALL' | 'M:YYYY-MM'
  _benchPrimary: 'SPY',    // benchmark for alpha spread, daily bars & capture ratio
  _benchMeta: {},          // hostId -> rendered geometry for hover/click/drag
  _benchSelectedDate: null,
  _benchDrag: {},          // hostId -> { down, startIdx, endIdx }

  async loadBenchmarkChart(hostId = 'modal-audit-bench-chart') {
    const el = document.getElementById(hostId);
    if (!el) return;
    if (!this._benchData) {
      if (!el.innerHTML) {
        el.innerHTML = `<div style="padding:14px 16px; border-radius:10px; background:var(--bg-subtle); border:1px solid var(--border); font-size:12px; color:var(--text-muted);">Loading index benchmark comparison…</div>`;
      }
      try {
        const r = await fetch('/api/trades/benchmark-curve');
        const j = r.ok ? await r.json() : null;
        if (j && j.success && j.dates && j.dates.length > 1) this._benchData = j;
      } catch (e) {}
    }
    if (!this._benchData) {
      el.innerHTML = '';
      return;
    }
    if (this._pendingBenchBook && this._benchData.books && this._benchData.books[this._pendingBenchBook]) {
      this._benchBook = this._pendingBenchBook;
      this._pendingBenchBook = null;
    }
    if (!this._benchData.books || !this._benchData.books[this._benchBook]) {
      this._benchBook = Object.keys((this._benchData && this._benchData.books) || {})[0] || 'picks_hold';
    }
    this.renderBenchmarkChart(hostId);
  },

  toggleBenchIndex(sym, hostId) {
    this._benchIndexes[sym] = !this._benchIndexes[sym];
    this.renderBenchmarkChart(hostId);
  },

  setBenchBook(bookKey, hostId) {
    this._benchBook = bookKey;
    if (this._benchCompareBook === bookKey) this._benchCompareBook = null;
    this.renderBenchmarkChart(hostId);
  },

  setBenchCompareBook(bookKey, hostId) {
    this._benchCompareBook = (bookKey && bookKey !== this._benchBook) ? bookKey : null;
    this.renderBenchmarkChart(hostId);
  },

  setBenchView(view, hostId) {
    this._benchView = view;
    if (view === 'monthly') this._benchRange = 'ALL';
    this.renderBenchmarkChart(hostId);
  },

  setBenchRange(range, hostId) {
    this._benchRange = range;
    this.renderBenchmarkChart(hostId);
  },

  setBenchPrimary(sym, hostId) {
    this._benchPrimary = sym;
    this._benchIndexes[sym] = true;
    this.renderBenchmarkChart(hostId);
  },

  _benchSlice(d) {
    const dates = d.dates || [];
    const n = dates.length;
    let i0 = 0, i1 = n - 1;
    const rng = this._benchRange || 'ALL';
    if (rng.startsWith('M:')) {
      const ym = rng.slice(2);
      const idxs = [];
      dates.forEach((dt, idx) => { if (String(dt).startsWith(ym)) idxs.push(idx); });
      if (idxs.length) {
        i0 = idxs[0];
        i1 = idxs[idxs.length - 1];
      }
    } else if (rng === '1W') i0 = Math.max(0, n - 6);
    else if (rng === '2W') i0 = Math.max(0, n - 11);
    else if (rng === '1M') i0 = Math.max(0, n - 22);
    else if (rng === '3M') i0 = Math.max(0, n - 64);

    if (i1 - i0 < 1 && i0 > 0) i0 = Math.max(0, i1 - 1);
    const rebase = (arr) => {
      const base = Number((arr && arr[i0]) || 0);
      const denom = Math.max(0.01, 1 + base / 100);
      const out = [];
      for (let i = i0; i <= i1; i++) {
        const v = Number((arr && arr[i]) || 0);
        out.push(Number((((1 + v / 100) / denom - 1) * 100).toFixed(2)));
      }
      return out;
    };
    const daily = (arr) => {
      const out = [];
      for (let i = i0; i <= i1; i++) {
        const cur = Number((arr && arr[i]) || 0);
        const prev = i > 0 ? Number((arr && arr[i - 1]) || 0) : cur;
        const denom = Math.max(0.01, 1 + prev / 100);
        out.push(i === 0 ? 0 : Number((((1 + cur / 100) / denom - 1) * 100).toFixed(2)));
      }
      return out;
    };
    return {
      i0, i1,
      dates: dates.slice(i0, i1 + 1),
      regime: (d.regime_bull || []).slice(i0, i1 + 1),
      rebase,
      daily,
    };
  },

  _benchMonthly(d, bookVals, idxMeta) {
    const dates = d.dates || [];
    const months = [];
    const byM = {};
    dates.forEach((dt, idx) => {
      const ym = String(dt).slice(0, 7);
      if (!byM[ym]) { byM[ym] = { ym, first: idx, last: idx }; months.push(byM[ym]); }
      byM[ym].last = idx;
    });
    const mRet = (arr, first, last) => {
      const bIdx = first > 0 ? first - 1 : first;
      const b = 1 + Number((arr && arr[bIdx]) || 0) / 100;
      const e = 1 + Number((arr && arr[last]) || 0) / 100;
      return Number(((e / Math.max(0.01, b) - 1) * 100).toFixed(2));
    };
    return months.map(m => {
      const row = { ym: m.ym, label: m.ym, book: mRet(bookVals, m.first, m.last), idx: {} };
      idxMeta.forEach(im => {
        const iv = d.indexes && d.indexes[im.k];
        if (iv) row.idx[im.k] = mRet(iv, m.first, m.last);
      });
      return row;
    });
  },

  _benchStats(bookCum, benchCum, bookDaily, benchDaily) {
    let beat = 0, totalDays = 0;
    let upB = 0, upI = 0, dnB = 0, dnI = 0;
    for (let i = 0; i < bookDaily.length; i++) {
      if (i === 0 && bookDaily[i] === 0 && benchDaily[i] === 0) continue;
      totalDays++;
      if (bookDaily[i] > benchDaily[i]) beat++;
      if (benchDaily[i] > 0.05) { upB += bookDaily[i]; upI += benchDaily[i]; }
      else if (benchDaily[i] < -0.05) { dnB += bookDaily[i]; dnI += benchDaily[i]; }
    }
    const maxDd = (cum) => {
      let peak = 1, dd = 0;
      for (const v of cum) {
        const eq = 1 + v / 100;
        if (eq > peak) peak = eq;
        const d = (eq / peak - 1) * 100;
        if (d < dd) dd = d;
      }
      return Number(dd.toFixed(2));
    };
    const activeDaily = [], activeAlpha = [];
    for (let i = 0; i < bookDaily.length; i++) {
      if (i === 0 && bookDaily[i] === 0 && benchDaily[i] === 0) continue;
      activeDaily.push(bookDaily[i]);
      activeAlpha.push(bookDaily[i] - benchDaily[i]);
    }
    const annRatio = (arr) => {
      if (arr.length < 3) return null;
      const mean = arr.reduce((a, b) => a + b, 0) / arr.length;
      const variance = arr.reduce((a, b) => a + (b - mean) ** 2, 0) / (arr.length - 1);
      const sd = Math.sqrt(variance);
      return sd > 1e-6 ? Number(((mean / sd) * Math.sqrt(252)).toFixed(2)) : null;
    };
    return {
      beat, totalDays,
      beatPct: totalDays ? Math.round((beat / totalDays) * 100) : null,
      upCap: upI > 0.1 ? Math.round((upB / upI) * 100) : null,
      dnCap: dnI < -0.1 ? Math.round((dnB / dnI) * 100) : null,
      bookDd: maxDd(bookCum),
      benchDd: maxDd(benchCum),
      sharpe: annRatio(activeDaily),
      infoRatio: annRatio(activeAlpha),
    };
  },

  _benchIdxFromEvt(evt, meta) {
    const rect = evt.currentTarget.getBoundingClientRect();
    if (!rect.width || meta.count < 1) return null;
    const relX = ((evt.clientX - rect.left) / rect.width) * meta.W;
    const clamped = Math.max(meta.padL, Math.min(meta.W - meta.padR, relX));
    const frac = (clamped - meta.padL) / Math.max(1, meta.plotW);
    const idx = meta.count === 1 ? 0 : (
      meta.barMode
        ? Math.max(0, Math.min(meta.count - 1, Math.floor(frac * meta.count)))
        : Math.max(0, Math.min(meta.count - 1, Math.round(frac * (meta.count - 1))))
    );
    return { idx, rect };
  },

  _benchDown(evt, hostId) {
    const meta = this._benchMeta && this._benchMeta[hostId];
    if (!meta || meta.view === 'monthly') return;
    const hit = this._benchIdxFromEvt(evt, meta);
    if (!hit) return;
    this._benchDrag[hostId] = { down: true, startIdx: hit.idx, endIdx: hit.idx, dragged: false };
  },

  _benchUp(evt, hostId) {
    const meta = this._benchMeta && this._benchMeta[hostId];
    const dr = this._benchDrag && this._benchDrag[hostId];
    if (!meta) return;
    if (dr && dr.down) {
      dr.down = false;
      if (dr.dragged && dr.startIdx !== dr.endIdx) {
        this._benchRenderDragSummary(hostId, Math.min(dr.startIdx, dr.endIdx), Math.max(dr.startIdx, dr.endIdx));
        return;
      }
    }
    const hit = this._benchIdxFromEvt(evt, meta);
    if (!hit) return;
    if (meta.onSelect) meta.onSelect(hit.idx);
  },

  _benchClearDrag(hostId) {
    this._benchDrag[hostId] = null;
    const box = document.getElementById(`${hostId}-drag`);
    if (box) box.style.display = 'none';
    const readout = document.getElementById(`${hostId}-measure`);
    if (readout) readout.style.display = 'none';
  },

  _benchRenderDragSummary(hostId, a, b) {
    const meta = this._benchMeta && this._benchMeta[hostId];
    const el = document.getElementById(`${hostId}-measure`);
    if (!meta || !el || !meta.measureHtml) return;
    el.innerHTML = meta.measureHtml(a, b) + ` <button onclick="AppWatchlist._benchClearDrag('${hostId}')" style="margin-left:8px; border:none; background:transparent; color:var(--text-muted); cursor:pointer; font-size:10px;">✕ clear</button>`;
    el.style.display = 'block';
  },

  _benchHover(evt, hostId) {
    const meta = this._benchMeta && this._benchMeta[hostId];
    if (!meta) return;
    const hit = this._benchIdxFromEvt(evt, meta);
    if (!hit) return;
    const { idx, rect } = hit;
    const cx = meta.xOf(idx);

    const dr = this._benchDrag && this._benchDrag[hostId];
    if (dr && dr.down) {
      dr.endIdx = idx;
      if (idx !== dr.startIdx) dr.dragged = true;
      const box = document.getElementById(`${hostId}-drag`);
      if (box && dr.dragged) {
        const x1 = Math.min(meta.xOf(dr.startIdx), cx), x2 = Math.max(meta.xOf(dr.startIdx), cx);
        box.setAttribute('x', x1.toFixed(1));
        box.setAttribute('width', Math.max(2, x2 - x1).toFixed(1));
        box.style.display = '';
        this._benchRenderDragSummary(hostId, Math.min(dr.startIdx, idx), Math.max(dr.startIdx, idx));
      }
    }

    const line = document.getElementById(`${hostId}-xhair`);
    if (line) { line.setAttribute('x1', cx.toFixed(1)); line.setAttribute('x2', cx.toFixed(1)); line.style.display = ''; }
    const dots = document.getElementById(`${hostId}-xdots`);
    if (dots && meta.dotsAt) dots.innerHTML = meta.dotsAt(idx, cx);

    const tip = document.getElementById(`${hostId}-tip`);
    if (tip) {
      tip.innerHTML = meta.tipHtml(idx);
      tip.style.display = 'block';
      const rightSide = (evt.clientX - rect.left) < rect.width * 0.55;
      tip.style.left = rightSide ? 'auto' : '12px';
      tip.style.right = rightSide ? '56px' : 'auto';
    }
  },

  _benchLeave(hostId) {
    const dr = this._benchDrag && this._benchDrag[hostId];
    if (dr && dr.down) dr.down = false;
    const line = document.getElementById(`${hostId}-xhair`);
    if (line) line.style.display = 'none';
    const dots = document.getElementById(`${hostId}-xdots`);
    if (dots) dots.innerHTML = '';
    const tip = document.getElementById(`${hostId}-tip`);
    if (tip) tip.style.display = 'none';
  },

  renderBenchmarkChart(hostId = 'modal-audit-bench-chart') {
    const el = document.getElementById(hostId);
    const d = this._benchData;
    if (!el || !d || !d.dates || d.dates.length < 2) return;

    const book = (d.books && d.books[this._benchBook]) || (d.books && d.books.picks_hold) || { label: 'Research Book', values: [] };
    const idxMeta = [
      { k: 'SPY', name: 'S&P 500', color: '#38bdf8' },
      { k: 'QQQ', name: 'NASDAQ', color: '#a855f7' },
      { k: 'IWM', name: 'Russell 2000', color: '#f59e0b' },
      { k: 'DIA', name: 'DJIA', color: '#94a3b8' },
    ];
    const primKey = (d.indexes && d.indexes[this._benchPrimary]) ? this._benchPrimary : 'SPY';
    const primMeta = idxMeta.find(m => m.k === primKey) || idxMeta[0];
    const sl = this._benchSlice(d);
    const bookCum = sl.rebase(book.values || []);
    const bookDaily = sl.daily(book.values || []);
    const primCum = sl.rebase((d.indexes && d.indexes[primKey]) || []);
    const primDaily = sl.daily((d.indexes && d.indexes[primKey]) || []);
    const stats = this._benchStats(bookCum, primCum, bookDaily, primDaily);

    const endBook = bookCum.length ? bookCum[bookCum.length - 1] : 0;
    const endPrim = primCum.length ? primCum[primCum.length - 1] : 0;
    const alphaEnd = Number((endBook - endPrim).toFixed(2));
    const fmtP = (v) => `${Number(v) >= 0 ? '+' : ''}${Number(v).toFixed(2)}%`;

    const isModal = hostId === 'modal-audit-bench-chart';
    const W = 860, H = isModal ? 155 : 200, padL = 12, padR = 52, padT = 14, padB = 22;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const view = this._benchView || 'cum';

    // Distinct months available for quick Month pills
    const monthKeys = [...new Set((d.dates || []).map(dt => String(dt).slice(0, 7)))];
    const fmtMonth = (ym) => {
      const [y, m] = ym.split('-');
      const mn = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][Number(m) - 1] || m;
      return `${mn} '${y.slice(2)}`;
    };

    let svgBody = '';
    let hoverMeta = null;

    if (view === 'monthly') {
      const mRows = this._benchMonthly(d, book.values || [], idxMeta);
      const activeIdx = idxMeta.filter(m => this._benchIndexes[m.k] && d.indexes && d.indexes[m.k]);
      const allV = mRows.flatMap(r => [r.book, ...activeIdx.map(m => r.idx[m.k] ?? 0)]).concat([0]);
      const minY = Math.min(-2, Math.floor(Math.min(...allV) - 1));
      const maxY = Math.max(2, Math.ceil(Math.max(...allV) + 1));
      const yOf = (v) => padT + ((maxY - v) / Math.max(0.01, maxY - minY)) * plotH;
      const yZero = yOf(0);
      const groupW = plotW / Math.max(1, mRows.length);
      const series = [{ k: 'BOOK', name: book.label, color: '#0284c7' }].concat(activeIdx);
      const barW = Math.min(28, Math.max(8, (groupW * 0.72) / series.length));

      const bars = mRows.map((r, gi) => {
        const gx = padL + gi * groupW + (groupW - barW * series.length) / 2;
        const rects = series.map((s, si) => {
          const v = s.k === 'BOOK' ? r.book : (r.idx[s.k] ?? 0);
          const y1 = yOf(Math.max(0, v)), y2 = yOf(Math.min(0, v));
          return `<rect x="${(gx + si * barW).toFixed(1)}" y="${y1.toFixed(1)}" width="${(barW - 2).toFixed(1)}" height="${Math.max(1.5, y2 - y1).toFixed(1)}" rx="2" fill="${s.color}" opacity="${s.k === 'BOOK' ? '0.95' : '0.78'}" />`;
        }).join('');
        const al = Number((r.book - (r.idx[primKey] ?? 0)).toFixed(2));
        const cx = padL + (gi + 0.5) * groupW;
        return rects +
          `<text x="${cx.toFixed(1)}" y="${(padT - 3).toFixed(1)}" fill="${al >= 0 ? '#10b981' : '#f43f5e'}" font-size="9.5" font-weight="800" text-anchor="middle" font-family="var(--font-mono)">α ${fmtP(al)}</text>` +
          `<text x="${cx.toFixed(1)}" y="${H - 6}" fill="var(--text-muted)" font-size="10.5" font-weight="700" text-anchor="middle" font-family="var(--font-mono)">${fmtMonth(r.ym)}</text>`;
      }).join('');
      const yTicks = [maxY, 0, minY].map(v =>
        `<text x="${W - 4}" y="${(yOf(v) + 3).toFixed(1)}" fill="var(--text-muted)" font-size="10" text-anchor="end" font-family="var(--font-mono)">${v > 0 ? '+' : ''}${v}%</text>`
      ).join('');
      svgBody = `<line x1="${padL}" y1="${yZero.toFixed(1)}" x2="${W - padR}" y2="${yZero.toFixed(1)}" stroke="#64748b" stroke-width="1" stroke-dasharray="3,3" />${bars}${yTicks}`;
      hoverMeta = {
        view, barMode: true, W, padL, padR, plotW, count: mRows.length,
        xOf: (i) => padL + ((i + 0.5) / Math.max(1, mRows.length)) * plotW,
        dotsAt: () => '',
        onSelect: (i) => {
          const r = mRows[i];
          if (!r) return;
          this._benchRange = `M:${r.ym}`;
          this._benchView = 'daily';
          this.renderBenchmarkChart(hostId);
        },
        tipHtml: (i) => {
          const r = mRows[i];
          const al = Number((r.book - (r.idx[primKey] ?? 0)).toFixed(2));
          return `<div style="font-weight:800; margin-bottom:3px;">${fmtMonth(r.ym)} (${r.ym}) <span style="opacity:0.65; font-weight:400;">· click to zoom</span></div>` +
            `<div style="color:#0284c7; font-weight:800;">Book: ${fmtP(r.book)} <span style="color:${al >= 0 ? '#10b981' : '#f43f5e'};">(α ${fmtP(al)} vs ${primKey})</span></div>` +
            activeIdx.map(m => `<div style="color:${m.color};">${m.name}: ${fmtP(r.idx[m.k] ?? 0)}</div>`).join('');
        },
      };
    } else if (view === 'daily') {
      const n = sl.dates.length;
      const allV = bookDaily.concat(primDaily, [0]);
      const minY = Math.min(-1, Math.floor(Math.min(...allV) - 0.5));
      const maxY = Math.max(1, Math.ceil(Math.max(...allV) + 0.5));
      const yOf = (v) => padT + ((maxY - v) / Math.max(0.01, maxY - minY)) * plotH;
      const yZero = yOf(0);
      const slotW = plotW / Math.max(1, n);
      const bw = Math.max(2, Math.min(12, slotW * 0.38));

      const bars = sl.dates.map((dt, i) => {
        const cx = padL + (i + 0.5) * slotW;
        const b = bookDaily[i], p = primDaily[i];
        const by1 = yOf(Math.max(0, b)), by2 = yOf(Math.min(0, b));
        const py1 = yOf(Math.max(0, p)), py2 = yOf(Math.min(0, p));
        const bg = sl.regime.length && sl.regime[i] === false
          ? `<rect x="${(padL + i * slotW).toFixed(1)}" y="${padT}" width="${slotW.toFixed(1)}" height="${plotH}" fill="rgba(244,63,94,0.06)" />` : '';
        return bg +
          `<rect x="${(cx - bw - 0.5).toFixed(1)}" y="${by1.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1.2, by2 - by1).toFixed(1)}" rx="1" fill="#0284c7" />` +
          `<rect x="${(cx + 0.5).toFixed(1)}" y="${py1.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1.2, py2 - py1).toFixed(1)}" rx="1" fill="${primMeta.color}" opacity="0.6" />`;
      }).join('');
      const tickIdxs = [...new Set([0, Math.floor((n - 1) / 3), Math.floor((2 * (n - 1)) / 3), n - 1])];
      const xTicks = tickIdxs.map(i =>
        `<text x="${(padL + (i + 0.5) * slotW).toFixed(1)}" y="${H - 6}" fill="var(--text-muted)" font-size="10" text-anchor="${i === 0 ? 'start' : (i === n - 1 ? 'end' : 'middle')}" font-family="var(--font-mono)">${sl.dates[i].slice(5)}</text>`
      ).join('');
      const yTicks = [maxY, 0, minY].map(v =>
        `<text x="${W - 4}" y="${(yOf(v) + 3).toFixed(1)}" fill="var(--text-muted)" font-size="10" text-anchor="end" font-family="var(--font-mono)">${v > 0 ? '+' : ''}${v}%</text>`
      ).join('');
      svgBody = `<line x1="${padL}" y1="${yZero.toFixed(1)}" x2="${W - padR}" y2="${yZero.toFixed(1)}" stroke="#64748b" stroke-width="1" stroke-dasharray="3,3" />${bars}${xTicks}${yTicks}`;
      hoverMeta = {
        barMode: true, W, padL, padR, plotW, count: n,
        xOf: (i) => padL + ((i + 0.5) / Math.max(1, n)) * plotW,
        dotsAt: () => '',
        tipHtml: (i) => {
          const b = bookDaily[i], p = primDaily[i], al = Number((b - p).toFixed(2));
          const reg = sl.regime.length ? (sl.regime[i] ? '<span style="color:#10b981;">🐂 SPY>20EMA</span>' : '<span style="color:#f43f5e;">🐻 SPY≤20EMA</span>') : '';
          return `<div style="font-weight:800; margin-bottom:2px;">${sl.dates[i]} ${reg}</div>` +
            `<div style="color:#0284c7; font-weight:800;">Book 1D: ${fmtP(b)} (Cum ${fmtP(bookCum[i])})</div>` +
            `<div style="color:${primMeta.color};">${primMeta.name} 1D: ${fmtP(p)} (Cum ${fmtP(primCum[i])})</div>` +
            `<div style="color:${al >= 0 ? '#10b981' : '#f43f5e'}; font-weight:800;">Day Alpha: ${fmtP(al)}</div>`;
        },
      };
    } else if (view === 'alpha') {
      const n = sl.dates.length;
      const spread = bookCum.map((v, i) => Number((v - (primCum[i] || 0)).toFixed(2)));
      const minY = Math.min(-1, Math.floor(Math.min(...spread, 0) - 0.5));
      const maxY = Math.max(1, Math.ceil(Math.max(...spread, 0) + 0.5));
      const xOf = (i) => padL + (i / Math.max(1, n - 1)) * plotW;
      const yOf = (v) => padT + ((maxY - v) / Math.max(0.01, maxY - minY)) * plotH;
      const yZero = yOf(0);
      const pts = spread.map((v, i) => `${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).join(' ');
      const area = `${xOf(0).toFixed(1)},${yZero.toFixed(1)} ${pts} ${xOf(n - 1).toFixed(1)},${yZero.toFixed(1)}`;
      const tone = spread[n - 1] >= 0 ? '#10b981' : '#f43f5e';
      const fill = spread[n - 1] >= 0 ? 'rgba(16,185,129,0.16)' : 'rgba(244,63,94,0.16)';
      const tickIdxs = [...new Set([0, Math.floor((n - 1) / 2), n - 1])];
      const xTicks = tickIdxs.map(i =>
        `<text x="${xOf(i).toFixed(1)}" y="${H - 6}" fill="var(--text-muted)" font-size="10" text-anchor="${i === 0 ? 'start' : (i === n - 1 ? 'end' : 'middle')}" font-family="var(--font-mono)">${sl.dates[i].slice(5)}</text>`
      ).join('');
      const yTicks = [maxY, 0, minY].map(v =>
        `<text x="${W - 4}" y="${(yOf(v) + 3).toFixed(1)}" fill="var(--text-muted)" font-size="10" text-anchor="end" font-family="var(--font-mono)">${v > 0 ? '+' : ''}${v}%</text>`
      ).join('');
      svgBody = `<line x1="${padL}" y1="${yZero.toFixed(1)}" x2="${W - padR}" y2="${yZero.toFixed(1)}" stroke="#64748b" stroke-width="1" stroke-dasharray="3,3" />` +
        `<polygon points="${area}" fill="${fill}" />` +
        `<polyline fill="none" stroke="${tone}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" points="${pts}" />${xTicks}${yTicks}`;
      hoverMeta = {
        W, padL, padR, plotW, count: n, xOf,
        dotsAt: (i, cx) => `<circle cx="${cx.toFixed(1)}" cy="${yOf(spread[i]).toFixed(1)}" r="4" fill="${tone}" stroke="var(--bg-surface)" stroke-width="1.5" />`,
        tipHtml: (i) => {
          const al = spread[i];
          return `<div style="font-weight:800; margin-bottom:2px;">${sl.dates[i]}</div>` +
            `<div style="color:${al >= 0 ? '#10b981' : '#f43f5e'}; font-weight:800;">Excess Alpha vs ${primKey}: ${fmtP(al)}</div>` +
            `<div style="color:var(--text-muted);">Book ${fmtP(bookCum[i])} · ${primKey} ${fmtP(primCum[i])}</div>`;
        },
      };
    } else {
      // Default: Cumulative % lines + Bear-regime shading + optional 2nd comparison book
      const n = sl.dates.length;
      const activeSeries = [{ k: 'BOOK', name: book.label, color: '#0284c7', width: 2.7, dash: '', vals: bookCum, daily: bookDaily }];
      const cmpBook = this._benchCompareBook && d.books && d.books[this._benchCompareBook];
      if (cmpBook) {
        activeSeries.push({ k: 'CMP', name: cmpBook.label, color: '#10b981', width: 2.2, dash: '5,3', vals: sl.rebase(cmpBook.values || []), daily: sl.daily(cmpBook.values || []) });
      }
      idxMeta.forEach(m => {
        if (this._benchIndexes[m.k] && d.indexes && d.indexes[m.k]) {
          activeSeries.push({ k: m.k, name: m.name, color: m.color, width: m.k === primKey ? 1.9 : 1.3, dash: '', vals: sl.rebase(d.indexes[m.k]), daily: sl.daily(d.indexes[m.k]) });
        }
      });
      const allV = activeSeries.flatMap(s => s.vals).concat([0]);
      const minY = Math.min(-2, Math.floor(Math.min(...allV) - 1));
      const maxY = Math.max(2, Math.ceil(Math.max(...allV) + 1));
      const xOf = (i) => padL + (i / Math.max(1, n - 1)) * plotW;
      const yOf = (v) => padT + ((maxY - v) / Math.max(0.01, maxY - minY)) * plotH;
      const yZero = yOf(0);
      const stepW = plotW / Math.max(1, n - 1);
      const bearShade = sl.regime.map((bull, i) =>
        bull === false ? `<rect x="${Math.max(padL, xOf(i) - stepW * 0.5).toFixed(1)}" y="${padT}" width="${stepW.toFixed(1)}" height="${plotH}" fill="rgba(244,63,94,0.06)" />` : ''
      ).join('');
      const paths = activeSeries.map(s => {
        const pts = s.vals.map((v, i) => `${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`).join(' ');
        return `<polyline fill="none" stroke="${s.color}" stroke-width="${s.width}" ${s.dash ? `stroke-dasharray="${s.dash}"` : ''} stroke-linejoin="round" stroke-linecap="round" points="${pts}" />`;
      }).join('');
      const tickIdxs = [...new Set([0, Math.floor((n - 1) / 3), Math.floor((2 * (n - 1)) / 3), n - 1])];
      const xTicks = tickIdxs.map(i =>
        `<text x="${xOf(i).toFixed(1)}" y="${H - 6}" fill="var(--text-muted)" font-size="10" text-anchor="${i === 0 ? 'start' : (i === n - 1 ? 'end' : 'middle')}" font-family="var(--font-mono)">${sl.dates[i].slice(5)}</text>`
      ).join('');
      const yTicks = [maxY, 0, minY].map(v =>
        `<text x="${W - 4}" y="${(yOf(v) + 3).toFixed(1)}" fill="var(--text-muted)" font-size="10" text-anchor="end" font-family="var(--font-mono)">${v > 0 ? '+' : ''}${v}%</text>`
      ).join('');
      svgBody = `${bearShade}<line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="var(--border)" stroke-width="0.6" />` +
        `<line x1="${padL}" y1="${yZero.toFixed(1)}" x2="${W - padR}" y2="${yZero.toFixed(1)}" stroke="#64748b" stroke-width="1" stroke-dasharray="3,3" />` +
        `<line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="var(--border)" stroke-width="0.8" />` +
        `${paths}${xTicks}${yTicks}`;
      hoverMeta = {
        W, padL, padR, plotW, count: n, xOf,
        dotsAt: (i, cx) => activeSeries.map(s =>
          `<circle cx="${cx.toFixed(1)}" cy="${yOf(s.vals[i]).toFixed(1)}" r="${s.k === 'BOOK' ? 4 : 3}" fill="${s.color}" stroke="var(--bg-surface)" stroke-width="1.5" />`
        ).join(''),
        tipHtml: (i) => {
          const reg = sl.regime.length ? (sl.regime[i] ? '<span style="color:#10b981;">🐂 SPY>20EMA</span>' : '<span style="color:#f43f5e;">🐻 SPY≤20EMA</span>') : '';
          const bVal = bookCum[i], pVal = primCum[i], al = Number((bVal - pVal).toFixed(2));
          return `<div style="font-weight:800; margin-bottom:2px;">${sl.dates[i]} ${reg}</div>` +
            activeSeries.map(s => {
              const v = s.vals[i], d1 = s.daily[i];
              const extra = s.k === 'BOOK' ? ` <span style="color:${al >= 0 ? '#10b981' : '#f43f5e'};">(α ${fmtP(al)})</span>` : '';
              return `<div style="color:${s.color}; font-weight:${s.k === 'BOOK' ? 800 : 600};">${s.name}: ${fmtP(v)} <span style="opacity:0.75;">(1D ${fmtP(d1)})</span>${extra}</div>`;
            }).join('');
        },
      };
    }
    // Shared day-select & drag-measure callbacks for all non-monthly views
    if (view !== 'monthly' && hoverMeta) {
      hoverMeta.view = view;
      hoverMeta.onSelect = (i) => {
        const dt = sl.dates[i];
        this._benchSelectedDate = (this._benchSelectedDate === dt) ? null : dt;
        this.renderBenchmarkChart(hostId);
      };
      hoverMeta.measureHtml = (a, b) => {
        const segRet = (cum) => {
          const e0 = Math.max(0.01, 1 + (cum[a] || 0) / 100);
          const e1 = 1 + (cum[b] || 0) / 100;
          return Number(((e1 / e0 - 1) * 100).toFixed(2));
        };
        const rb = segRet(bookCum), rp = segRet(primCum), ra = Number((rb - rp).toFixed(2));
        return `<b>📏 ${sl.dates[a]} → ${sl.dates[b]} (${b - a}d):</b> Book <b style="color:${rb >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(rb)}</b> · ${primKey} <b style="color:${rp >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(rp)}</b> · Alpha <b style="color:${ra >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(ra)}</b>`;
      };
    }
    this._benchMeta[hostId] = hoverMeta;

    const btnStyle = (on, accent = '#0284c7') =>
      `padding:2px 8px; font-size:10px; font-weight:800; cursor:pointer; ${on ? `border-color:${accent}; color:${accent}; background:rgba(2,132,199,0.12);` : ''}`;

    const bookSelectOpts = Object.entries(d.books || {}).map(([k, b]) =>
      `<option value="${k}" ${k === this._benchBook ? 'selected' : ''}>${b.label} (${b.n})</option>`
    ).join('');
    const bookSelect = `<select onchange="AppWatchlist.setBenchBook(this.value,'${hostId}')" title="Select curve to compare against market indexes" style="width:auto; max-width:340px; flex:0 0 auto; font-size:11px; padding:3px 8px; border-radius:6px; border:1px solid #0284c7; background:rgba(2,132,199,0.08); color:#0284c7; font-weight:800; cursor:pointer;">${bookSelectOpts}</select>`;
    const activeBookDays = bookDaily.filter((v, idx) => idx > 0 && Math.abs(v) > 0.0001).length;

    const cmpOpts = Object.entries(d.books || {}).filter(([k]) => k !== this._benchBook).map(([k, b]) =>
      `<option value="${k}" ${this._benchCompareBook === k ? 'selected' : ''}>+ ${b.label}</option>`
    ).join('');
    const cmpSelect = view === 'cum' && cmpOpts ? `
      <select onchange="AppWatchlist.setBenchCompareBook(this.value,'${hostId}')" title="Overlay a 2nd research book as dashed emerald line" style="width:auto; max-width:190px; flex:0 0 auto; font-size:10px; padding:2px 6px; border-radius:4px; border:1px solid var(--border); background:var(--bg-surface); color:${this._benchCompareBook ? '#10b981' : 'var(--text-muted)'}; font-weight:700; cursor:pointer;">
        <option value="">Compare 2nd book…</option>
        ${cmpOpts}
      </select>` : '';

    // Day Contributors Drill-Down Drawer (populated when user clicks any date on the chart)
    let drillHtml = '';
    if (this._benchSelectedDate && view !== 'monthly') {
      const selIdx = sl.dates.indexOf(this._benchSelectedDate);
      if (selIdx !== -1) {
        const dt = this._benchSelectedDate;
        const allContribs = (d.daily_contributors && d.daily_contributors[dt]) || [];
        const isBullDay = sl.regime.length ? sl.regime[selIdx] !== false : true;
        const wantBook = this._benchBook === 'regime_switched' ? (isBullDay ? 'picks_hold' : 'shorts_r') : this._benchBook;
        const contribs = allContribs.filter(c => !c.book || c.book === wantBook);
        const b1d = bookDaily[selIdx], p1d = primDaily[selIdx], al1d = Number((b1d - p1d).toFixed(2));
        const regLbl = sl.regime.length ? (isBullDay ? '🐂 SPY > 20 EMA' : '🐻 SPY ≤ 20 EMA') : '';
        const chips = contribs.length ? contribs.slice(0, 8).map(c => {
          const tc = (c.ret_pct ?? 0) >= 0 ? '#10b981' : '#f43f5e';
          const metric = c.r !== undefined ? `${c.r >= 0 ? '+' : ''}${Number(c.r).toFixed(2)}R` : fmtP(c.ret_pct);
          return `<button onclick="if(window.AppSwing) AppSwing.openReportModal('${dt}','${c.ticker}','plan',event)" title="Click for ${c.ticker} dossier (${c.side || 'LONG'})" style="display:inline-flex; align-items:center; gap:5px; padding:2px 8px; border-radius:4px; border:1px solid var(--border); background:var(--bg-surface); font-family:var(--font-mono); font-size:10.5px; cursor:pointer;"><b style="color:var(--cyan);">${c.ticker}</b><span style="color:${tc}; font-weight:800;">${metric}</span></button>`;
        }).join('') : `<span style="color:var(--text-muted); font-size:10.5px;">No ${wantBook.replace('_', ' ')} exits/movers recorded on ${dt}.</span>`;
        drillHtml = `
          <div id="${hostId}-drill" style="margin-top:6px; padding:7px 10px; border-radius:6px; background:var(--bg-subtle); border:1px solid var(--cyan); font-size:11px;">
            <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:5px; font-family:var(--font-mono);">
              <span><b>📌 ${dt}</b> ${regLbl} · Book 1D <b style="color:${b1d >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(b1d)}</b> · ${primKey} 1D <b>${fmtP(p1d)}</b> · Day α <b style="color:${al1d >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(al1d)}</b></span>
              <button onclick="AppWatchlist._benchSelectedDate=null; AppWatchlist.renderBenchmarkChart('${hostId}')" style="border:none; background:transparent; color:var(--text-muted); cursor:pointer; font-size:11px;">✕</button>
            </div>
            <div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center;">
              <span style="font-size:10px; color:var(--text-muted); font-weight:700;">Top movers:</span>
              ${chips}
            </div>
          </div>`;
      }
    }

    const viewBtns = [
      ['cum', '📈 Cumulative'],
      ['daily', '📊 By Day'],
      ['monthly', '📅 By Month'],
      ['alpha', '⚡ Alpha Spread'],
    ].map(([k, lbl]) =>
      `<button class="btn secondary" onclick="AppWatchlist.setBenchView('${k}','${hostId}')" style="${btnStyle(view === k, '#10b981')}">${lbl}</button>`
    ).join('');

    const rangeBtns = ['1W', '2W', '1M', '3M', 'ALL'].map(r =>
      `<button class="btn secondary" onclick="AppWatchlist.setBenchRange('${r}','${hostId}')" style="${btnStyle(this._benchRange === r)}">${r}</button>`
    ).concat(monthKeys.map(ym =>
      `<button class="btn secondary" onclick="AppWatchlist.setBenchRange('M:${ym}','${hostId}')" style="${btnStyle(this._benchRange === 'M:' + ym, '#a855f7')}">${fmtMonth(ym)}</button>`
    )).join('');

    const idxPills = idxMeta.map(m => {
      const on = Boolean(this._benchIndexes[m.k]);
      const isPrim = m.k === primKey;
      const rebased = (d.indexes && d.indexes[m.k]) ? sl.rebase(d.indexes[m.k]) : [0];
      const endV = rebased.length ? rebased[rebased.length - 1] : 0;
      return `<span style="display:inline-flex; align-items:center; border-radius:999px; border:1.5px solid ${on ? m.color : 'var(--border)'}; background:${on ? 'var(--bg-surface)' : 'var(--bg-subtle)'}; opacity:${on ? 1 : 0.5}; overflow:hidden;">
        <button onclick="AppWatchlist.toggleBenchIndex('${m.k}','${hostId}')" title="Toggle ${m.name} line" style="display:inline-flex; align-items:center; gap:5px; padding:3px 8px; font-size:10.5px; font-weight:700; cursor:pointer; border:none; background:transparent; color:var(--text-main);">
          <span style="width:8px; height:8px; border-radius:50%; background:${m.color}; display:inline-block;"></span>
          <span>${m.name}</span>
          <span style="font-family:var(--font-mono); font-size:10px; color:${endV >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(endV)}</span>
        </button>
        <button onclick="AppWatchlist.setBenchPrimary('${m.k}','${hostId}')" title="Measure Alpha & Capture vs ${m.name}" style="padding:3px 6px; font-size:9px; font-weight:800; cursor:pointer; border:none; border-left:1px solid var(--border); background:${isPrim ? m.color : 'transparent'}; color:${isPrim ? '#fff' : 'var(--text-muted)'};">${isPrim ? '★ BASE' : 'vs'}</button>
      </span>`;
    }).join('');

    el.innerHTML = `
      <details open style="background:var(--bg-surface); border:1px solid var(--border); border-radius:8px; padding:8px 12px;">
        <summary style="cursor:pointer; display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; list-style:none;">
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; font-size:12px; color:var(--text-main);">
            <b>Index Benchmark</b>
            <span onclick="event.stopPropagation()">${bookSelect}</span>
            <b style="color:${endBook >= 0 ? '#10b981' : '#f43f5e'}; font-family:var(--font-mono);">${fmtP(endBook)}</b>
            <span style="font-size:11px; color:var(--text-muted); font-family:var(--font-mono);">vs ${primMeta.name} ${fmtP(endPrim)} · Alpha <b style="color:${alphaEnd >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(alphaEnd)}</b></span>
          </div>
          <div style="display:flex; gap:4px; flex-wrap:wrap; align-items:center;" onclick="event.stopPropagation()">
            ${viewBtns}${cmpSelect}
            <span style="color:var(--border); padding:0 2px;">|</span>
            ${rangeBtns}
          </div>
        </summary>

        <!-- Attribution Strip: Alpha, Win Days, Up/Down Capture, Max DD, Sharpe & IR -->
        <div style="display:flex; gap:12px; flex-wrap:wrap; font-family:var(--font-mono); font-size:10.5px; margin-top:6px; padding:4px 10px; background:var(--bg-subtle); border-radius:6px; border:1px solid var(--border);">
          <span>Alpha vs ${primKey}: <b style="color:${alphaEnd >= 0 ? '#10b981' : '#f43f5e'};">${fmtP(alphaEnd)}</b></span>
          <span>Beat ${primKey}: <b>${stats.beat}/${stats.totalDays}d${stats.beatPct !== null ? ` (${stats.beatPct}%)` : ''}</b></span>
          <span>Capture: <b style="color:#10b981;">Up ${stats.upCap !== null ? stats.upCap + '%' : '–'}</b> / <b style="color:${stats.dnCap !== null && stats.dnCap < 80 ? '#10b981' : '#f59e0b'};">Down ${stats.dnCap !== null ? stats.dnCap + '%' : '–'}</b></span>
          <span>Max DD: <b style="color:#f43f5e;">${stats.bookDd.toFixed(1)}%</b> <span style="color:var(--text-muted);">(vs ${primKey} ${stats.benchDd.toFixed(1)}%)</span></span>
          ${activeBookDays >= 20 && stats.sharpe !== null ? `<span>Sharpe: <b style="color:${stats.sharpe >= 0 ? '#10b981' : '#f43f5e'};">${stats.sharpe.toFixed(2)}</b></span>` : ''}
          <span title="Information Ratio = annualized daily alpha / tracking error">IR: <b style="color:${(stats.infoRatio || 0) >= 0 ? '#10b981' : '#f43f5e'};">${stats.infoRatio !== null ? stats.infoRatio.toFixed(2) : '–'}</b></span>
          ${sl.regime.some(x => x === false) ? `<span style="margin-left:auto; color:#f43f5e; font-size:9.5px;">■ Rose shade = SPY ≤ 20 EMA</span>` : ''}
        </div>

        <div id="${hostId}-measure" style="display:none; margin-top:4px; padding:3px 8px; border-radius:5px; background:rgba(2,132,199,0.1); border:1px solid rgba(2,132,199,0.35); font-family:var(--font-mono); font-size:10.5px;"></div>

        <!-- Interactive SVG Canvas: hover crosshair, click day/month to drill down, drag to measure range -->
        <div style="position:relative; margin-top:3px;">
          <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:${isModal ? 112 : 185}px; display:block; cursor:crosshair; user-select:none;"
               onmousedown="AppWatchlist._benchDown(event, '${hostId}')"
               onmousemove="AppWatchlist._benchHover(event, '${hostId}')"
               onmouseup="AppWatchlist._benchUp(event, '${hostId}')"
               ondblclick="AppWatchlist._benchClearDrag('${hostId}')"
               onmouseleave="AppWatchlist._benchLeave('${hostId}')">
            <rect id="${hostId}-drag" x="0" y="${padT}" width="0" height="${plotH}" fill="rgba(2,132,199,0.16)" stroke="rgba(2,132,199,0.5)" stroke-width="0.8" style="display:none; pointer-events:none;" />
            ${svgBody}
            <line id="${hostId}-xhair" x1="0" y1="${padT}" x2="0" y2="${H - padB}" stroke="var(--text-muted)" stroke-width="1" stroke-dasharray="2,2" style="display:none; pointer-events:none;" />
            <g id="${hostId}-xdots" style="pointer-events:none;"></g>
          </svg>
          <div id="${hostId}-tip" style="display:none; position:absolute; top:8px; right:56px; pointer-events:none; background:var(--bg-card, var(--bg-surface)); border:1px solid var(--border); border-radius:6px; padding:6px 9px; font-family:var(--font-mono); font-size:10.5px; line-height:1.45; box-shadow:0 4px 12px rgba(0,0,0,0.25); z-index:5;"></div>
        </div>
        ${drillHtml}
        <div style="font-size:9.5px; color:var(--text-muted); margin-top:3px;">
          ${view === 'monthly' ? 'Click any month group to zoom into its daily bars' : 'Click any day to inspect top movers · Drag across chart to measure any custom date range (double-click to clear)'}
        </div>

        <div style="display:flex; align-items:center; gap:7px; flex-wrap:wrap; margin-top:6px;">
          <span style="font-size:10px; font-weight:700; color:var(--text-muted); margin-right:2px;">Benchmarks:</span>
          <span style="display:inline-flex; align-items:center; gap:5px; border-radius:999px; padding:3px 10px; font-size:10.5px; font-weight:800; border:1.5px solid #0284c7; color:#0284c7;">
            <span style="width:9px; height:9px; border-radius:50%; background:#0284c7; display:inline-block;"></span>${book.label} ${fmtP(endBook)}
          </span>
          ${idxPills}
        </div>
      </details>`;
  },

  renderAuditKpis(s) {
    const container = document.getElementById('modal-audit-kpi-strip');
    if (!container) return;

    const winRate = s.resolved_win_rate !== undefined ? Number(s.resolved_win_rate).toFixed(1) : '0.0';
    const wonCount = s.won_count || 0;
    const lostCount = s.lost_count || 0;
    const avgWin = Number(s.avg_win || 0);
    const avgLoss = Number(s.avg_loss || 0);
    const net = Number(s.net_profit || 0);
    const netSign = net >= 0 ? '+' : '-';
    const netColor = net >= 0 ? '#10b981' : '#f43f5e';
    const pf = s.profit_factor !== undefined ? Number(s.profit_factor).toFixed(2) : '0.00';
    const actCount = s.actionable_count || 0;
    const winNote = (s.window && s.window > 0) ? `Last ${s.window}` : 'All Time';

    container.style.cssText = 'display:grid; grid-template-columns:repeat(auto-fit, minmax(158px, 1fr)); gap:10px; margin:0;';
    container.innerHTML = `
      <div class="perf-kpi-card win-rate" style="cursor:pointer;" onclick="AppWatchlist.setAuditTab('WON')" title="Click to filter to won trades">
        <span class="perf-kpi-title" title="Modelled from plan levels, not your fills. Under 200 resolved plans this is not a verdict.">🏆 Modelled Win Rate (${winNote})</span>
        <div class="perf-kpi-val" style="color:#10b981; white-space:nowrap;">
          ${winRate}%
          <span class="perf-kpi-sub" style="white-space:normal;">(${wonCount}W / ${lostCount}L${wonCount + lostCount < 200 ? ', n<200' : ''})</span>
        </div>
      </div>

      <div class="perf-kpi-card avg-win" style="cursor:pointer;" onclick="AppWatchlist.setAuditTab('STOPPED')" title="Average realized win vs average stop-out">
        <span class="perf-kpi-title">⚖️ Avg Win / Avg Loss</span>
        <div class="perf-kpi-val" style="white-space:nowrap; font-size:17px;">
          <span style="color:#34d399;">+${avgWin.toFixed(2)}R</span> <span style="color:var(--text-muted); font-weight:400;">/</span> <span style="color:#f87171;">-${Math.abs(avgLoss).toFixed(2)}R</span>
        </div>
        <div class="perf-kpi-sub" style="margin-top:2px;">${wonCount}W · ${lostCount}L</div>
      </div>

      <div class="perf-kpi-card net-alpha">
        <span class="perf-kpi-title">💰 Net Return (${winNote})</span>
        <div class="perf-kpi-val" style="color:${netColor}; white-space:nowrap;">
          ${netSign}${Math.abs(net).toFixed(2)}R
          <span class="perf-kpi-sub" style="white-space:normal;">(${pf} Profit Factor)</span>
        </div>
      </div>

      <div class="perf-kpi-card alpha-vs-spy" title="Shares only: each plan's return (R x plan risk%) minus SPY's return over its exact entry-to-exit window (never charging post-stop market drops).">
        <span class="perf-kpi-title">🎯 Alpha vs SPY</span>
        <div class="perf-kpi-val" style="color:${(s.mean_alpha_vs_spy_pct || 0) >= 0 ? '#10b981' : '#f43f5e'}; white-space:nowrap;">
          ${s.mean_alpha_vs_spy_pct === null || s.mean_alpha_vs_spy_pct === undefined ? '–' : `${Number(s.mean_alpha_vs_spy_pct) >= 0 ? '+' : ''}${Number(s.mean_alpha_vs_spy_pct).toFixed(2)}%`}
          <span class="perf-kpi-sub" style="white-space:normal;">${s.beat_spy_pct === null || s.beat_spy_pct === undefined ? 'no matched sample' : `${s.beat_spy_pct}% beat SPY (n=${s.alpha_sample || 0})`}</span>
        </div>
      </div>

      <div class="perf-kpi-card veto-lift" onclick="AppWatchlist.setAuditTab('SHADOW')" style="cursor:pointer;" title="Zero-lookahead Deep Research test: Approved dossier outcome minus Vetoed/Rejected dossier outcome (meaningful once total n >= 50). Click to inspect Shadow/Vetoed rows.">
        <span class="perf-kpi-title">🧠 Deep Research Lift</span>
        <div class="perf-kpi-val" style="color:${((s.veto_lift && (s.veto_lift.lift_alpha_pct ?? s.veto_lift.lift_r)) || 0) >= 0 ? '#10b981' : '#f43f5e'}; white-space:nowrap;">
          ${(() => {
            const vl = s.veto_lift || {};
            if (vl.lift_alpha_pct !== null && vl.lift_alpha_pct !== undefined) return `${vl.lift_alpha_pct >= 0 ? '+' : ''}${Number(vl.lift_alpha_pct).toFixed(2)}%`;
            if (vl.lift_r !== null && vl.lift_r !== undefined) return `${vl.lift_r >= 0 ? '+' : ''}${Number(vl.lift_r).toFixed(2)}R`;
            return '–';
          })()}
          <span class="perf-kpi-sub" style="white-space:normal;">${(() => {
            const vl = s.veto_lift || {};
            return `${vl.approved_n || 0} ok vs ${vl.vetoed_n || 0} vetoed${vl.ready ? '' : ' (n<50)'}`;
          })()}</span>
        </div>
      </div>

      <div class="perf-kpi-card actionable" style="cursor:pointer;" onclick="AppWatchlist.setAuditTab('ACTIVE')" title="Historical plans currently open in trade (NOT new entry triggers today)">
        <span class="perf-kpi-title">💼 Open In-Trade</span>
        <div class="perf-kpi-val" style="color:#f59e0b; white-space:nowrap;">
          ${actCount} Open
          <span class="perf-kpi-sub" style="white-space:normal;">${s.stalking_count || 0} Stalking</span>
        </div>
      </div>
    `;
  },

  renderAuditTableOnly(trades) {
    const tbody = document.getElementById('audit-table-tbody');
    if (!tbody) return;

    if (!trades || trades.length === 0) {
      tbody.innerHTML = `<tr><td colspan="8" style="text-align:center; padding:40px; color:var(--text-muted);">No suggested trades match this filter on this page.</td></tr>`;
      return;
    }

    tbody.innerHTML = trades.map(t => {
      const isOptions = t.trade_type === 'OPTIONS';
      const isIncome = t.trade_type === 'INCOME';
      const isLayered = String(t.trade_structure || '').startsWith('LAYERED_');
      const isShort = String(t.side || '').toUpperCase() === 'SHORT';
      const typeBadge = isIncome
        ? `<span class="pill green" style="font-size:10px; padding:1px 6px; font-weight:700;"
               title="Income structure — credit capture.">💵 INCOME</span>`
        : isOptions
        ? `<span class="pill cyan" style="font-size:10px; padding:1px 6px; font-weight:700;">⚡ OPTIONS</span>`
        : isLayered
        ? `<span class="pill blue" style="font-size:10px; padding:1px 6px; font-weight:700;">🪜 LAYERED</span>`
        : `<span class="pill blue" style="font-size:10px; padding:1px 6px; font-weight:700;">SHARES</span>`;

      let statusBadge = '';
      const st = (t.status || 'STALKING').toUpperCase();
      if (st === 'TARGET_HIT' || st === 'COMPLETED') {
        statusBadge = `<span class="pill green" style="font-size:10.5px; padding:2px 7px; font-weight:800;">🏁 TARGET HIT</span>`;
      } else if (st === 'STOP_BREACHED' || st === 'INVALIDATED' || st === 'STOPPED') {
        statusBadge = `<span class="pill red" style="font-size:10.5px; padding:2px 7px; font-weight:800;">🛑 STOPPED</span>`;
      } else if (st === 'IN_TRADE') {
        statusBadge = `<span class="pill cyan" style="font-size:10.5px; padding:2px 7px; font-weight:800;"><span class="dot pulse"></span>💼 IN TRADE</span>`;
      } else if (st === 'IN_ZONE') {
        statusBadge = `<span class="pill green" style="font-size:10.5px; padding:2px 7px; font-weight:800;">🎯 IN ZONE</span>`;
      } else if (st === 'MISSED_RUNAWAY') {
        statusBadge = `<span class="pill" style="font-size:10px; padding:2px 6px; opacity:0.7;">RUNAWAY</span>`;
      } else {
        statusBadge = `<span class="pill amber" style="font-size:10.5px; padding:2px 7px; font-weight:700;">⏳ WAITING</span>`;
      }

      // Key levels text
      let levelsHtml = '';
      if (isOptions) {
        const strikes = (t.long_strike && t.short_strike) ? `$${t.long_strike}/$${t.short_strike}` : '';
        const exp = (t.options_expiration && t.options_expiration !== 'N/A') ? t.options_expiration : '';
        const debit = t.target_debit > 0 ? `$${Number(t.target_debit).toFixed(2)} Debit` : 'Credit';
        const maxP = Number(t.max_profit || 0).toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 2 });
        const maxL = Number(t.max_loss || 0).toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 2 });
        levelsHtml = `<div style="font-size:11.5px; font-weight:600;">${strikes} ${exp} (${debit})</div>
                      <div style="font-size:10.5px; color:var(--text-muted);">Max: +$${maxP} / -$${maxL}</div>`;
      } else {
        const entryStr = t.entry_price ? `$${Number(t.entry_price).toFixed(2)}` : '--';
        const stopStr = t.tactical_stop ? `$${Number(t.tactical_stop).toFixed(2)}` : '--';
        const t1Str = t.target_1 ? `$${Number(t.target_1).toFixed(2)}` : '--';
        levelsHtml = `<div style="font-size:11.5px; font-weight:600;">Entry: ${entryStr} • Stop: ${stopStr}</div>
                      <div style="font-size:10.5px; color:var(--text-muted);">Target: ${t1Str}</div>`;
      }

      // Spot and distance
      const spot = Number(t.last_price || 0);
      const spotStr = spot > 0 ? `$${spot.toFixed(2)}` : '--';
      const dist = t.distance_to_entry_pct;
      let distStr = '--';
      let distColor = 'var(--text-muted)';
      if (dist !== null && dist !== undefined) {
        distStr = dist === 0 ? '0.0% (In Zone)' : `${dist > 0 ? '+' : ''}${dist.toFixed(1)}%`;
        distColor = Math.abs(dist) <= 1.5 ? '#10b981' : (dist > 0 ? '#f59e0b' : '#94a3b8');
      }

      // PnL (R-Multiple) & ROC %
      let pnlDisplay = '—';
      let rocDisplay = '—';
      let pnlColor = 'var(--text-muted)';

      if (t.r_multiple !== null && t.r_multiple !== undefined) {
        const rVal = Number(t.r_multiple);
        const rSign = rVal > 0 ? '+' : (rVal < 0 ? '-' : '');
        pnlDisplay = `${rSign}${Math.abs(rVal).toFixed(2)} R`;
        pnlColor = rVal >= 0 ? '#10b981' : '#f87171';
        if (isOptions && t.max_loss && Number(t.max_loss) > 0) {
          rocDisplay = `${rSign}${(rVal * 100).toFixed(1)}%`;
        }
      }

      if (!isOptions && t.pnl_pct !== null && t.pnl_pct !== undefined && (st === 'IN_TRADE' || st === 'TARGET_HIT' || st === 'STOPPED' || st === 'STOP_BREACHED')) {
        const pPct = Number(t.pnl_pct);
        const pSign = pPct > 0 ? '+' : (pPct < 0 ? '-' : '');
        rocDisplay = `${pSign}${Math.abs(pPct).toFixed(1)}%`;
      }

      const repDate = t.report_date || t.date || '';
      const hasRep = Boolean(t.has_deep_research);
      return `
        <tr style="border-bottom:1px solid var(--border); transition:background 0.15s;" onmouseover="this.style.background='var(--bg-subtle)'" onmouseout="this.style.background='transparent'">
          <td style="padding:10px 14px;">
            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
              <span style="font-family:'Outfit',sans-serif; font-size:14px; font-weight:800; color:${hasRep ? 'var(--cyan)' : 'var(--text-main)'}; ${hasRep ? 'cursor:pointer;' : ''}" ${hasRep ? `onclick="AppSwing.openReportModal('${repDate}', '${t.ticker}', 'plan')" title="Click to open ${t.ticker} Deep Research Dossier (${repDate})"` : ''}>${t.ticker}</span>
              ${isShort ? `<span class="pill red" style="font-size:9px; padding:1px 5px; font-weight:800;">SHORT</span>` : ''}
              ${hasRep ? `<button class="btn secondary" onclick="AppSwing.openReportModal('${repDate}', '${t.ticker}', 'plan')" style="padding:1px 6px; font-size:9.5px; font-weight:700; color:var(--cyan); border-color:rgba(6,182,212,0.4);" title="Open Deep Research Dossier (${repDate})">🔬 Dossier</button>` : ''}
              <button class="btn secondary" onclick="if(window.AppChat) AppChat.openChatWithPrompt('Evaluate $${t.ticker} (${t.trade_label || t.trade_structure}) against its plan: status ${st}, spot ${spotStr}.', '${t.ticker}')" style="padding:1px 5px; font-size:9.5px; font-weight:700; color:var(--blue);" title="Ask Rev Chat about ${t.ticker}">💬</button>
            </div>
            <div style="font-size:11px; color:var(--text-muted); margin-top:2px;">${t.date}${hasRep && repDate !== t.date ? ` · report ${repDate}` : ''}</div>
          </td>
          <td style="padding:10px 14px;">
            <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
              ${typeBadge}
              <span style="font-size:10px; font-weight:700; color:var(--text-muted);">${t.side}</span>
              ${t.setup_lane ? `<span class="pill" style="font-size:9.5px; padding:1px 5px; font-weight:700;">${t.setup_lane}</span>` : ''}
              ${(() => { const tkClean = String(t.ticker || '').replace(/[^A-Z0-9._^-]/gi, ''); return (this._groupByThesis && Number(t.extra_legs || 0) > 0) ? `<button onclick="const i=document.getElementById('audit-search-input'); if(i) i.value='${tkClean}'; AppWatchlist.setAuditSearch('${tkClean}');" class="pill blue" title="Click to inspect all ${Number(t.extra_legs) + 1} vehicle legs (Shares, Layered, Options) for ${tkClean}" style="cursor:pointer; font-size:9.5px; padding:1px 5px; font-weight:800; border:none;">+${Number(t.extra_legs)} legs</button>` : ''; })()}
            </div>
            <div style="font-size:12px; font-weight:600; color:var(--text-main); margin-top:2px;">${t.trade_label || t.trade_structure}</div>
          </td>
          <td style="padding:10px 14px;">
            ${levelsHtml}
          </td>
          <td style="padding:10px 14px;">
            ${statusBadge}
          </td>
          <td style="padding:10px 14px; text-align:right;">
            <div style="font-family:'JetBrains Mono',monospace; font-size:12.5px; font-weight:700;">${spotStr}</div>
            <div style="font-size:10.5px; font-weight:600; color:${distColor};">${distStr}</div>
          </td>
          <td style="padding:10px 14px; text-align:right;">
            <span style="font-family:'JetBrains Mono',monospace; font-size:13px; font-weight:800; color:${pnlColor};">${pnlDisplay}</span>
            ${(t.alpha_vs_spy_pct !== null && t.alpha_vs_spy_pct !== undefined) ? `<div style="font-family:'JetBrains Mono',monospace; font-size:10px; font-weight:700; color:${Number(t.alpha_vs_spy_pct) >= 0 ? '#10b981' : '#f87171'};" title="Trade return minus SPY return over matched dates">α ${Number(t.alpha_vs_spy_pct) >= 0 ? '+' : ''}${Number(t.alpha_vs_spy_pct).toFixed(2)}% vs SPY</div>` : ''}
          </td>
          <td style="padding:10px 14px; text-align:right;">
            <span style="font-family:'JetBrains Mono',monospace; font-size:12px; font-weight:700; color:${pnlColor};">${rocDisplay}</span>
          </td>
          <td style="padding:10px 14px; max-width:240px;">
            <div style="font-size:11.5px; color:var(--text-muted); line-height:1.35;">${t.outcome_notes || '--'}</div>
          </td>
        </tr>
      `;
    }).join('');
  }
};

// Global escape listener for audit modal
window.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    const auditModal = document.getElementById('modal-watchlist-audit');
    if (auditModal && auditModal.style.display !== 'none') {
      window.AppWatchlist.closeAuditModal();
    }
  }
});

// Self-initialize only where a watchlist surface exists; other desks load it through App.switchDesk.
function bootWatchlist() {
  if (!document.getElementById('watchlist-content-container') && !document.getElementById('swing-radar-widget')) return;
  if (window.AppWatchlist) window.AppWatchlist.loadWatchlist();
}
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bootWatchlist);
} else {
  bootWatchlist();
}

