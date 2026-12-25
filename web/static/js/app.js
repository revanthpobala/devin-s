/**
 * Main Application Bootstrap & Lifecycle Orchestrator
 */
window.addEventListener('pageshow', (e) => { if (e.persisted) window.location.reload(); });

window.App = {
  _deskPath(desk) {
    if (desk === 'rulelab') return '/journal';
    return desk === 'swing' ? '/radar' : `/${desk}`;
  },

  navigateTo(desk) {
    if (!desk) return;
    this.switchDesk(desk);
    if (!document.getElementById(`desk-pane-${desk === 'ops' ? 'logs' : desk}`) && desk !== 'screener') return;
    const path = this._deskPath(desk);
    try {
      if (window.location.pathname !== path) {
        window.history.pushState({ desk }, '', path);
      }
      const titleMap = {
        today: 'Today Operations',
        swing: 'Radar Screening',
        radar: 'Radar Screening',
        alerts: 'Alerts & Screener',
        trades: 'Trade Ideas & Orders',
        portfolio: 'Portfolio & Positions',
        intraday: '0DTE Execution Desk',
        watchlist: 'Target Watchlist',
        journal: 'Trade Ledger & Journal',
        record: 'Closed P&L Record',
        logs: 'Operations & Telemetry'
      };
      document.title = `REV TERMINAL — ${titleMap[desk] || desk.toUpperCase()}`;
    } catch (e) {}
  },

  switchDesk(desk) {
    if (desk === 'screener') {
      desk = 'alerts';
      if (window.AppAlerts && typeof window.AppAlerts.switchSubTab === 'function') {
        window.AppAlerts.switchSubTab('schwab');
      }
    }
    
    if (desk === 'ops') desk = 'logs';

    // Each page ships only its own pane: a desk this page does not contain needs a real page load.
    if (!document.getElementById(`desk-pane-${desk}`)) {
      const path = this._deskPath(desk);
      if (window.location.pathname !== path) window.location.assign(path);
      return;
    }

    window.AppState.currentDesk = desk;
    
    const allDesks = ['today', 'swing', 'alerts', 'watchlist', 'trades', 'portfolio', 'intraday', 'journal', 'record', 'rulelab', 'logs'];
    allDesks.forEach(d => {
      const pane = document.getElementById(`desk-pane-${d}`);
      if (pane) pane.style.display = (d === desk) ? 'flex' : 'none';
      const btn = document.getElementById(`btn-desk-${d}`);
      if (btn) btn.className = `desk-nav-btn ${d === desk ? 'active' : ''}`;
      const navItem = document.getElementById(`nav-item-${d}`);
      if (navItem) navItem.className = `nav-item ${d === desk || (d === 'journal' && (desk === 'record' || desk === 'rulelab')) ? 'active' : ''}`;
    });

    const ledgerBtn = document.getElementById('btn-desk-ledger');
    if (ledgerBtn) {
      if (desk === 'journal' || desk === 'record' || desk === 'rulelab') {
        ledgerBtn.className = 'desk-nav-btn active';
      } else {
        ledgerBtn.className = 'desk-nav-btn';
      }
    }

    const uConsole = document.getElementById('universal-console-station');
    if (uConsole) {
      if (desk === 'today' || desk === 'journal' || desk === 'record' || desk === 'rulelab') {
        uConsole.style.display = 'none';
      } else {
        uConsole.style.display = 'block';
      }
    }

    if (desk === 'today' && window.AppDesk) {
      window.AppDesk.loadToday();
    } else if (desk === 'journal' && window.AppDesk) {
      window.AppDesk.loadJournal();
    } else if (desk === 'record' && window.AppDesk) {
      window.AppDesk.loadRecord();
    } else if (desk === 'rulelab' && window.AppDesk) {
      window.AppDesk.loadRuleLab();
    } else if (desk === 'swing' && window.AppSwing) {
      window.AppSwing.refreshResearchQueue();
    } else if (desk === 'alerts' && window.AppAlerts) {
      if (window.AppAlerts._activeSubTab === 'schwab' && window.AppSwing) {
        window.AppSwing.loadSchwabScreener();
      } else {
        window.AppAlerts.loadAlerts();
      }
    } else if (desk === 'watchlist' && window.AppWatchlist) {
      window.AppWatchlist.loadWatchlist();
    } else if (desk === 'trades' && window.AppTrades) {
      window.AppTrades.loadSuggestedTrades();
      if (window.AppSwing && typeof window.AppSwing.loadCalibrationScoreboard === 'function') {
        window.AppSwing.loadCalibrationScoreboard();
      }
    } else if (desk === 'portfolio' && window.AppPortfolio) {
      window.AppPortfolio.loadPortfolio();
    } else if (desk === 'intraday' && window.AppIntraday) {
      window.AppIntraday.loadIntradayPositions();
    } else if (desk === 'logs' && window.AppLogs) {
      window.AppLogs.loadDedicatedLogs();
    }
  },

  async loadAllTickersDatalist() {
    try {
      const data = await window.AppApi.getTickers();
      const dl = document.getElementById('rev-tickers-datalist');
      if (dl && data.tickers) {
        dl.innerHTML = `
          <option value="AUTO">🤖 Auto-Detect from Prompt</option>
          <option value="GENERAL">🌐 General Market / Any Stock</option>
          ${data.tickers.map(t => `<option value="${t}">${t}</option>`).join('')}
        `;
      }
    } catch (e) {
      console.error('Failed to load tickers datalist', e);
    }
  },

  toggleTheme() {
    if (window.AppShell) window.AppShell.toggleTheme();
  },

  setTheme(theme) {
    if (window.AppShell) window.AppShell.setTheme(theme);
  },

  initTheme() {
    if (window.AppShell) window.AppShell.initTheme();
  },

  init() {
    console.log('🚀 REV TERMINAL booting...');

    // 0. Initialize theme (defaults to clean Light)
    this.initTheme();

    // 1. Initialize REV CHAT resize handlers
    if (window.AppChat) {
      window.AppChat.initChatResize();
    }

    // 2. Initial Data Loading: Status and Tickers
    if (window.AppUtils && window.AppUtils.initCompanyNames) {
      window.AppUtils.initCompanyNames();
    }
    if (window.AppStatus) window.AppStatus.updateStatus();
    this.loadAllTickersDatalist();

    // Detect desk from current page path and load ONLY the active desk
    const pathParts = window.location.pathname.split('/').filter(Boolean);
    let activeDesk = 'today';
    if (pathParts.length > 0) {
      const p = pathParts[0].toLowerCase();
      if (['today', 'swing', 'radar', 'alerts', 'screener', 'watchlist', 'trades', 'portfolio', 'intraday', 'journal', 'record', 'logs'].includes(p)) {
        activeDesk = (p === 'radar') ? 'swing' : p;
      }
    }
    this.switchDesk(activeDesk);

    // 3. Fast Poll Loop (2.5s) for Live Status, Logs, and Active Desk Positions
    let fastTick = 0;
    setInterval(() => {
      if (document.hidden) return;
      fastTick += 1;
      const desk = window.AppState && window.AppState.currentDesk;
      const closedToday = desk === 'today' && window.AppDesk && window.AppDesk._lastPremarketMode === 'CLOSED';
      if (window.AppStatus && (!closedToday || (fastTick % 2 === 1))) window.AppStatus.updateStatus();
      if (window.AppLogs && (desk === 'logs' || (desk !== 'today' && desk !== 'journal' && desk !== 'record' && desk !== 'rulelab'))) {
        window.AppLogs.loadLogs();
      }
      if (window.AppIntraday && (desk === 'intraday' || desk === 'portfolio')) {
        window.AppIntraday.loadIntradayPositions();
      }
      if (desk === 'logs' && window.AppLogs) {
        window.AppLogs.loadDedicatedLogs();
      } else if (desk === 'alerts' && window.AppAlerts) {
        window.AppAlerts.loadAlerts();
      }
    }, 2500);

    // 4. Slow Poll Loop (6s) gated to the visible desk
    let slowTick = 0;
    setInterval(() => {
      if (document.hidden) return;
      slowTick += 1;
      const desk = window.AppState && window.AppState.currentDesk;
      if (window.AppWatchlist && (desk === 'watchlist' || desk === 'swing' || desk === 'trades')) {
        window.AppWatchlist.loadWatchlist();
      }
      if (desk === 'trades' && window.AppTrades) {
        window.AppTrades.loadSuggestedTrades();
      }
      if (window.AppSwing && (desk === 'swing' || desk === 'watchlist') && (slowTick % 5 === 1)) {
        window.AppSwing.loadTastytradeAlerts();
      }
      if (desk === 'today' && window.AppDesk) {
        const closed = window.AppDesk._lastPremarketMode === 'CLOSED';
        if (!closed || (slowTick % 5 === 1)) window.AppDesk.loadToday(true);
      }
    }, 6000);

    // 5. 1-Minute (60s) Auto-Refresh for Live Ticker Prices, Radar & Calibration Scoreboard
    setTimeout(() => {
      if (document.hidden) return;
      const desk = window.AppState && window.AppState.currentDesk;
      if (window.AppWatchlist && (desk === 'watchlist' || desk === 'swing')) {
        window.AppWatchlist.pollRealtimeSilently();
      }
    }, 3000);

    setInterval(() => {
      if (document.hidden) return;
      const desk = window.AppState && window.AppState.currentDesk;
      if (window.AppWatchlist && (desk === 'watchlist' || desk === 'swing')) {
        window.AppWatchlist.pollRealtimeSilently();
      }
      if (window.AppSwing && (desk === 'trades' || desk === 'swing')) {
        window.AppSwing.loadCalibrationScoreboard();
      }
    }, 60000);

    // Refresh immediately when returning to a hidden tab
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) return;
      const desk = window.AppState && window.AppState.currentDesk;
      if (window.AppStatus) window.AppStatus.updateStatus();
      if (desk === 'today' && window.AppDesk) {
        window.AppDesk.loadToday(true);
      } else if ((desk === 'watchlist' || desk === 'swing') && window.AppWatchlist) {
        window.AppWatchlist.loadWatchlist();
      } else if (desk === 'trades' && window.AppTrades) {
        window.AppTrades.loadSuggestedTrades();
      }
    });

    // 6. Default REV CHAT focus is ALWAYS broad market on a fresh page load.
    //    A ticker may only be focused by an explicit action (deep link below, opening a dossier,
    //    the focus box, or a position query). Without this reset a stale deep link / last-opened
    //    report left the chat pinned to one symbol indefinitely.
    if (window.AppChat && typeof window.AppChat.clearRevChatFocus === 'function') {
      window.AppChat.clearRevChatFocus();
    }

    // 7. Deep Link Handler for Tickers & Research URLs (runs last so an explicit link can re-focus)
    this.handleDeepLinks();
    window.addEventListener('popstate', () => this.handleDeepLinks());
  },

  handleDeepLinks() {
    try {
      const urlParams = new URLSearchParams(window.location.search);
      const pathParts = window.location.pathname.split('/').filter(Boolean);
      
      let directTicker = urlParams.get('ticker') || urlParams.get('sym');
      let directDate = urlParams.get('date');
      let directTab = urlParams.get('tab');

      // Check path /research/{ticker}
      if (!directTicker && pathParts.length >= 2 && pathParts[0].toLowerCase() === 'research') {
        directTicker = pathParts[1];
        if (pathParts.length >= 3 && !directDate) {
          directDate = pathParts[2];
        }
      }

      // Check hash #research/{ticker} or #report/{ticker}
      const hashMatch = window.location.hash.match(/#\/?(?:research|report|dossier)\/([A-Za-z0-9._-]+)(?:\/([0-9-]+))?/i);
      if (!directTicker && hashMatch) {
        directTicker = hashMatch[1];
        if (hashMatch[2] && !directDate) {
          directDate = hashMatch[2];
        }
      }

      // Check desk routing parameter (e.g. ?desk=trades, ?desk=radar, ?desk=screener, ?desk=portfolio, ?desk=watchlist)
      let directDesk = urlParams.get('desk') || (window.location.hash.startsWith('#desk-') ? window.location.hash.replace('#desk-', '') : (window.location.hash.startsWith('#') ? window.location.hash.slice(1) : null));
      if (!directDesk && pathParts.length >= 1) {
        const potentialDesk = pathParts[0].toLowerCase();
        if (['today', 'swing', 'radar', 'alerts', 'screener', 'watchlist', 'trades', 'portfolio', 'intraday', 'journal', 'record', 'logs'].includes(potentialDesk)) {
          directDesk = potentialDesk;
        }
      }

      if (directDesk) {
        directDesk = directDesk.toLowerCase().trim();
        if (directDesk === 'radar') directDesk = 'swing';
        if (directDesk === 'screener') directDesk = 'screener'; // switchDesk maps to alerts + schwab
        if (['today', 'swing', 'alerts', 'screener', 'watchlist', 'trades', 'portfolio', 'intraday', 'journal', 'record', 'logs'].includes(directDesk)) {
          this.switchDesk(directDesk);
        }
      }

      if (directTicker) {
        directTicker = directTicker.toUpperCase().trim();
        console.log(`[DeepLink] Auto-opening research dossier for $${directTicker}...`);
        setTimeout(() => {
          if (window.AppSwing && typeof window.AppSwing.openReportModal === 'function') {
            window.AppSwing.openReportModal(directDate || null, directTicker, directTab || null);
          }
        }, 500);
      }
    } catch (e) {
      console.warn('[DeepLink] Error parsing deep link:', e);
    }
  }
};

// Start application when DOM is ready
document.addEventListener('DOMContentLoaded', () => {
  window.App.init();
});
