/**
 * Centralized API Client
 */
window.AppApi = {
  async request(url, options = {}) {
    const timeoutMs = options.timeoutMs || 10000;
    const controller = new AbortController();
    const timeoutErr = new Error(`API request timed out after ${timeoutMs}ms for ${url}`);
    timeoutErr.name = 'TimeoutError';
    const timer = setTimeout(() => controller.abort(timeoutErr), timeoutMs);
    try {
      const fetchOpts = { ...options, signal: options.signal || controller.signal };
      delete fetchOpts.timeoutMs;
      const res = await fetch(url, fetchOpts);
      if (!res.ok) throw new Error(`API request failed: ${res.status} ${res.statusText}`);
      return await res.json();
    } catch (err) {
      if (controller.signal.aborted && controller.signal.reason) {
        throw controller.signal.reason;
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  },

  async getStatus() {
    const res = await fetch('/api/status');
    if (!res.ok) throw new Error(`Failed to fetch status: ${res.status}`);
    return await res.json();
  },

  async getAlertsHistory(date, symbol, strategy) {
    const p = new URLSearchParams();
    if (date) p.append('date', date);
    if (symbol) p.append('symbol', symbol);
    if (strategy) p.append('strategy', strategy);
    const q = p.toString() ? `?${p.toString()}` : '';
    const res = await fetch(`/api/alerts/history${q}`);
    if (!res.ok) throw new Error(`Failed to fetch alerts: ${res.status}`);
    return await res.json();
  },

  async getSessions(limit = 30) {
    const res = await fetch(`/api/research/sessions?limit=${encodeURIComponent(limit)}`);
    if (!res.ok) throw new Error(`Failed to fetch sessions: ${res.status}`);
    return await res.json();
  },

  async getJobs(date) {
    const q = date ? `?date=${encodeURIComponent(date)}` : '';
    const res = await fetch(`/api/jobs${q}`);
    if (!res.ok) throw new Error(`Failed to fetch jobs: ${res.status}`);
    return await res.json();
  },

  async killJob(jobId) {
    const res = await fetch(`/api/jobs/${jobId}/kill`, { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to kill job: ${res.status}`);
    return await res.json();
  },

  async wrapUpJob(jobId) {
    const res = await fetch(`/api/jobs/${jobId}/wrap-up`, { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to request wrap-up: ${res.status}`);
    return await res.json();
  },

  async killProcess(pid) {
    const res = await fetch('/api/processes/kill', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pid })
    });
    if (!res.ok) throw new Error(`Failed to terminate process: ${res.status}`);
    return await res.json();
  },

  async startOrchestrator() {
    const res = await fetch('/api/orchestrator/start', { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to start orchestrator: ${res.status}`);
    return await res.json();
  },

  async stopOrchestrator() {
    const res = await fetch('/api/orchestrator/stop', { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to stop orchestrator: ${res.status}`);
    return await res.json();
  },

  _watchTargetsEtag: null,

  async getWatchTargets() {
    const headers = {};
    if (this._watchTargetsEtag) {
      headers['If-None-Match'] = this._watchTargetsEtag;
    }
    const res = await fetch('/api/watch-targets', { headers });
    if (res.status === 304) return { notModified: true };
    if (!res.ok) throw new Error(`Failed to fetch watch targets: ${res.status}`);
    const etag = res.headers.get('ETag');
    if (etag) this._watchTargetsEtag = etag;
    return await res.json();
  },

  async getSuggestedTrades() {
    const res = await fetch('/api/trades/suggested');
    if (!res.ok) throw new Error(`Failed to fetch suggested trades: ${res.status}`);
    return await res.json();
  },

  async getTradesAudit(params = {}) {
    const q = new URLSearchParams();
    if (params.tab) q.set('tab', params.tab);
    if (params.search) q.set('search', params.search);
    if (params.page) q.set('page', params.page);
    if (params.page_size) q.set('page_size', params.page_size);
    if (params.window !== undefined) q.set('window', params.window);
    if (params.primary_only !== undefined) q.set('primary_only', String(Boolean(params.primary_only)));
    if (params.sort) q.set('sort', params.sort);
    const qs = q.toString() ? `?${q.toString()}` : '';
    const res = await fetch(`/api/trades/audit${qs}`);
    if (!res.ok) throw new Error(`Failed to fetch trades audit: ${res.status}`);
    return await res.json();
  },

  async evaluateTradesAudit(window = 100) {
    const res = await fetch(`/api/trades/audit/evaluate?window=${encodeURIComponent(window)}`, { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to evaluate trades audit: ${res.status}`);
    return await res.json();
  },

  async getCompanyNames() {
    const res = await fetch('/api/company-names');
    if (!res.ok) throw new Error(`Failed to fetch company names: ${res.status}`);
    return await res.json();
  },

  async getResearchQueue(date) {
    const q = date ? `?date=${encodeURIComponent(date)}` : '';
    const res = await fetch(`/api/research/queue${q}`);
    if (!res.ok) throw new Error(`Failed to fetch research queue: ${res.status}`);
    return await res.json();
  },

  async getSchwabScreenerCandidates(date, side = 'long') {
    const params = new URLSearchParams();
    if (date) params.append('date', date);
    if (side) params.append('side', side);
    const q = params.toString() ? `?${params.toString()}` : '';
    const res = await fetch(`/api/screener/schwab-pre-move${q}`);
    if (!res.ok) throw new Error(`Failed to fetch Schwab screener: ${res.status}`);
    return await res.json();
  },

  async runSchwabScreenerScan(top = 5, autoScrape = false, side = 'long') {
    const res = await fetch('/api/screener/run-schwab-scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ top, auto_scrape: autoScrape, side })
    });
    if (!res.ok) throw new Error(`Failed to run Schwab screener: ${res.status}`);
    return await res.json();
  },

  async runAutonomousScreenerScan(top = 10, side = 'long', autoMax = 3) {
    const res = await fetch('/api/screener/run-autonomous-scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ top, side, autonomous: true, auto_max: autoMax })
    });
    if (!res.ok) throw new Error(`Failed to run autonomous screener scan: ${res.status}`);
    return await res.json();
  },

  async getSchwabScanStatus() {
    try {
      const res = await fetch('/api/screener/schwab-scan-status');
      if (!res.ok) return { running: false };
      return await res.json();
    } catch (e) {
      return { running: false };
    }
  },

  async pollWatchTargets() {
    const res = await fetch('/api/watch-targets/poll', { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to trigger watch targets poll: ${res.status}`);
    return await res.json();
  },

  async deleteWatchTarget(ticker, date) {
    const res = await fetch('/api/watch-targets/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ticker, date })
    });
    if (!res.ok) throw new Error(`Failed to delete watch target: ${res.status}`);
    return await res.json();
  },

  async getTastytradeAlerts() {
    const res = await fetch('/api/tastytrade-alerts');
    if (!res.ok) throw new Error(`Failed to fetch Tastytrade alerts: ${res.status}`);
    return await res.json();
  },

  async getWatchAlerts(limit = 50, ticker = '') {
    const q = ticker ? `?limit=${limit}&ticker=${encodeURIComponent(ticker)}` : `?limit=${limit}`;
    const res = await fetch(`/api/watch-alerts${q}`);
    if (!res.ok) throw new Error(`Failed to fetch watch alerts: ${res.status}`);
    return await res.json();
  },

  async getIntradaySignals() {
    const res = await fetch('/api/intraday/signals');
    if (!res.ok) throw new Error(`Failed to fetch intraday signals: ${res.status}`);
    return await res.json();
  },

  async getAlertsHistory(limit = 1000, date = null, symbol = null, strategy = null) {
    let url = `/api/alerts/history?limit=${limit}`;
    if (date) url += `&date=${encodeURIComponent(date)}`;
    if (symbol) url += `&symbol=${encodeURIComponent(symbol)}`;
    if (strategy) url += `&strategy=${encodeURIComponent(strategy)}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch alert history: ${res.status}`);
    return await res.json();
  },

  async checkGmailAlerts() {
    const res = await fetch('/api/alerts/check-gmail', { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to trigger Gmail check: ${res.status}`);
    return await res.json();
  },

  async createTastytradeAlert(data) {
    const res = await fetch('/api/tastytrade-alerts/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data)
    });
    if (!res.ok) throw new Error(`Failed to create alert: ${res.status}`);
    return await res.json();
  },

  async modifyTastytradeAlert(data) {
    const res = await fetch('/api/tastytrade-alerts/modify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data)
    });
    if (!res.ok) throw new Error(`Failed to modify alert: ${res.status}`);
    return await res.json();
  },

  async deleteTastytradeAlert(alertId) {
    const res = await fetch(`/api/tastytrade-alerts/${alertId}`, { method: 'DELETE' });
    if (!res.ok) throw new Error(`Failed to delete alert: ${res.status}`);
    return await res.json();
  },

  async deleteAllTastytradeAlerts() {
    const res = await fetch('/api/tastytrade-alerts/all', { method: 'DELETE' });
    if (!res.ok) throw new Error(`Failed to delete all alerts: ${res.status}`);
    return await res.json();
  },

  async getReports(date = null) {
    const url = date ? `/api/reports?date=${encodeURIComponent(date)}` : '/api/reports';
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch reports: ${res.status}`);
    return await res.json();
  },

  _reportBundleCache: new Map(),
  _reportBundleInFlight: new Map(),

  async getReportBundle(date, ticker, forceRefresh = false) {
    if (date && !ticker) {
      ticker = date;
      date = 'latest';
    }
    const d = (date || 'latest').trim();
    const sym = (ticker || '').toUpperCase().trim();
    const cacheKey = `${d}_${sym}`;
    const now = Date.now();

    if (!forceRefresh && this._reportBundleCache.has(cacheKey)) {
      const hit = this._reportBundleCache.get(cacheKey);
      if (now - hit.ts < 60000) { // 60s client-side instant cache
        return hit.data;
      }
    }

    if (this._reportBundleInFlight.has(cacheKey)) {
      return await this._reportBundleInFlight.get(cacheKey);
    }

    const fetchPromise = (async () => {
      try {
        const res = await fetch(`/api/report/${encodeURIComponent(d)}/${encodeURIComponent(sym)}`);
        if (!res.ok) throw new Error(`Failed to fetch report bundle: ${res.status}`);
        const data = await res.json();
        this._reportBundleCache.set(cacheKey, { ts: Date.now(), data });
        return data;
      } finally {
        this._reportBundleInFlight.delete(cacheKey);
      }
    })();

    this._reportBundleInFlight.set(cacheKey, fetchPromise);
    return await fetchPromise;
  },

  prefetchReportBundle(date, ticker) {
    if (!ticker) return;
    const d = (date || 'latest').trim();
    const sym = ticker.toUpperCase().trim();
    const cacheKey = `${d}_${sym}`;
    if (this._reportBundleCache.has(cacheKey) || this._reportBundleInFlight.has(cacheKey)) return;
    if (window.requestIdleCallback) {
      window.requestIdleCallback(() => this.getReportBundle(d, sym).catch(() => {}));
    } else {
      setTimeout(() => this.getReportBundle(d, sym).catch(() => {}), 150);
    }
  },

  async getTickerQuote(ticker) {
    const res = await fetch(`/api/quote/${encodeURIComponent(ticker)}`);
    if (!res.ok) throw new Error(`Failed to fetch quote: ${res.status}`);
    return await res.json();
  },

  async getQuotes(tickers = []) {
    const results = {};
    await Promise.all(tickers.map(async sym => {
      try {
        const q = await this.getTickerQuote(sym);
        if (q) results[sym] = q;
      } catch (e) {}
    }));
    return results;
  },

  async getIndexQuotes(refresh = false) {
    const url = `/api/indexes${refresh ? '?refresh=true' : ''}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch index quotes: ${res.status}`);
    return await res.json();
  },

  async getOptionsFlow(ticker, refresh = false) {
    const url = `/api/options-flow/${encodeURIComponent(ticker)}${refresh ? '?refresh=true' : ''}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch options flow: ${res.status}`);
    return await res.json();
  },

  async getOptionsFlowHistory(ticker, days = 30) {
    const url = `/api/options-flow/${encodeURIComponent(ticker)}/history?days=${days}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch options history: ${res.status}`);
    return await res.json();
  },

  async getOptionsSweepsHistory(ticker, date = null, days = 30) {
    const dateParam = date ? `&date=${encodeURIComponent(date)}` : '';
    const url = `/api/options-flow/${encodeURIComponent(ticker)}/sweeps?days=${days}${dateParam}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch options sweeps history: ${res.status}`);
    return await res.json();
  },

  async getDarkPool(ticker, force = false) {
    const url = `/api/darkpool/${encodeURIComponent(ticker)}${force ? '?force=true' : ''}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch dark pool tape: ${res.status}`);
    return await res.json();
  },

  async getDarkPoolAiSummary(ticker, force = false) {
    const url = `/api/darkpool/${encodeURIComponent(ticker)}/ai-summary${force ? '?force=true' : ''}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch dark pool AI summary: ${res.status}`);
    return await res.json();
  },

  async getPositions() {
    const res = await fetch('/api/positions');
    if (!res.ok) throw new Error(`Failed to fetch positions: ${res.status}`);
    return await res.json();
  },

  async closePosition(ticker) {
    const res = await fetch(`/api/positions/${encodeURIComponent(ticker)}/close`, { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to close position: ${res.status}`);
    return await res.json();
  },

  async flattenIntraday() {
    const res = await fetch('/api/positions/flatten-intraday', { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to flatten intraday: ${res.status}`);
    return await res.json();
  },

  async simulate0DTE(payload) {
    const res = await fetch('/api/intraday/simulate-eval', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!res.ok) throw new Error(`Failed to evaluate 0DTE: ${res.status}`);
    return await res.json();
  },

  async triggerResearch(ticker, mode = 'full', date = null, force = false, tier = 'MID') {
    const res = await fetch('/api/research/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ticker, mode, date, force, tier })
    });
    if (!res.ok) {
      let msg = `Failed to run research (${res.status})`;
      try {
        const errData = await res.json();
        if (errData && errData.detail) msg = errData.detail;
      } catch (_) {
        try {
          const errText = await res.text();
          if (errText) msg = errText;
        } catch (_2) {}
      }
      throw new Error(msg);
    }
    return await res.json();
  },

  async syncAlerts() {
    const res = await fetch('/api/alerts/sync', { method: 'POST' });
    if (!res.ok) throw new Error(`Failed to trigger sync: ${res.status}`);
    return await res.json();
  },

  async getLogs(channel = 'all', jobId = null) {
    let url = `/api/logs?channel=${encodeURIComponent(channel)}`;
    if (jobId) url = `/api/logs?job_id=${encodeURIComponent(jobId)}`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Failed to fetch logs: ${res.status}`);
    return await res.json();
  },

  async getTickers() {
    const res = await fetch('/api/tickers');
    if (!res.ok) throw new Error(`Failed to fetch tickers: ${res.status}`);
    return await res.json();
  }
};

