/**
 * Shared terminal shell: one navigation model, one settings control, one theme owner.
 * Keep this dependency-free so every desk (including standalone reports) uses the same shell.
 */
(function () {
  'use strict';

  const NAV_ITEMS = [
    { desk: 'today', href: '/today', icon: '⚡', label: 'Today' },
    { desk: 'swing', href: '/radar', icon: '🎯', label: 'Radar' },
    { desk: 'alerts', href: '/alerts', icon: '🚨', label: 'Alerts' },
    { desk: 'trades', href: '/trades', icon: '💡', label: 'Trades' },
    { desk: 'portfolio', href: '/portfolio', icon: '💼', label: 'Portfolio' },
    { desk: 'flow', href: '/options-flow', icon: '🌊', label: 'Flow' },
    { desk: 'intraday', href: '/intraday', icon: '⚡', label: '0DTE' },
    { desk: 'watchlist', href: '/watchlist', icon: '📡', label: 'Watchlist' },
    { desk: 'journal', href: '/journal', icon: '📖', label: 'Ledger' },
    { desk: 'logs', href: '/logs', icon: '⚙️', label: 'Ops' },
  ];

  function activeDesk() {
    const first = (window.location.pathname.split('/').filter(Boolean)[0] || 'today').toLowerCase();
    if (first === 'cockpit') return 'today';
    if (first === 'radar' || first === 'swing') return 'swing';
    if (first === 'screener') return 'alerts';
    if (first === 'flow' || first === 'options-flow') return 'flow';
    if (first === 'ops') return 'logs';
    if (first === 'research') return '';
    return NAV_ITEMS.some((item) => item.desk === first) ? first : 'today';
  }

  function navHtml() {
    const active = activeDesk();
    return NAV_ITEMS.map((item) => {
      const isActive = item.desk === active;
      return `<a class="nav-item${isActive ? ' active' : ''}" href="${item.href}" id="nav-item-${item.desk}" data-desk="${item.desk}" title="${item.label}">` +
        `<span class="nav-icon">${item.icon}</span><span class="nav-label">${item.label}</span></a>`;
    }).join('');
  }

  function normalizeNavigation() {
    const nav = document.querySelector('.site-header-nav');
    if (nav) {
      nav.innerHTML = navHtml();
      if (!nav.dataset.shellBound) {
        nav.dataset.shellBound = '1';
        nav.addEventListener('click', (event) => {
          const link = event.target.closest('a[data-desk]');
          if (!link) return;
          const desk = link.dataset.desk;
          const pane = document.getElementById(`desk-pane-${desk}`);
          if (!pane || !window.App || typeof window.App.navigateTo !== 'function') return;
          event.preventDefault();
          window.App.navigateTo(desk);
        });
      }
    }

    // The standalone dossier uses a compact desk picker because its header also carries report controls.
    const dropdown = document.getElementById('desk-menu-dropdown');
    if (dropdown) {
      dropdown.innerHTML = NAV_ITEMS.map((item) =>
        `<a href="${item.href}" class="desk-menu-item">${item.icon} ${item.label}</a>`
      ).join('');
    }
  }

  function updateThemeControls(theme) {
    document.querySelectorAll('#settings-modal #btn-theme-toggle').forEach((btn) => {
      btn.innerHTML = theme === 'light' ? '☀️ Light' : '🌙 Dark';
      btn.setAttribute('aria-label', `Switch to ${theme === 'light' ? 'dark' : 'light'} theme`);
    });
  }

  function setTheme(theme) {
    const next = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', next);
    try { localStorage.setItem('cockpit_theme', next); } catch (e) {}
    updateThemeControls(next);
    if (window.AppDesk && typeof window.AppDesk.refreshStandaloneOptionsFlow === 'function') {
      setTimeout(() => window.AppDesk.refreshStandaloneOptionsFlow(), 0);
    }
  }

  function initTheme() {
    let saved = 'light';
    try { saved = localStorage.getItem('cockpit_theme') || 'light'; } catch (e) {}
    document.documentElement.setAttribute('data-theme', saved === 'dark' ? 'dark' : 'light');
    updateThemeControls(saved === 'dark' ? 'dark' : 'light');
  }

  function settingsMarkup() {
    return `
      <div class="modal-content settings-modal-content">
        <div class="modal-header settings-modal-header">
          <div class="settings-title"><span>⚙️</span><span>SETTINGS &amp; SYSTEM STATUS</span></div>
          <button type="button" class="btn secondary settings-close" data-settings-close>✕ Close</button>
        </div>
        <div class="settings-modal-body">
          <section class="settings-section settings-requires-status">
            <div class="settings-section-title">System status</div>
            <div class="settings-status-grid">
              <div class="settings-status-card"><span class="settings-status-label">Market</span><button type="button" class="pill sys-pill" id="pill-market"><span class="dot"></span><span id="txt-market">Checking…</span></button></div>
              <div class="settings-status-card"><span class="settings-status-label">LLM server</span><button type="button" class="pill sys-pill" id="pill-llm"><span class="dot"></span><span id="txt-llm">LLM</span></button></div>
              <div class="settings-status-card"><span class="settings-status-label">Schwab</span><button type="button" class="pill sys-pill" id="pill-schwab"><span class="dot"></span><span id="txt-schwab">Schwab</span></button></div>
              <div class="settings-status-card"><span class="settings-status-label">Ingestor</span><button type="button" class="pill sys-pill" id="pill-tracker"><span class="dot"></span><span id="txt-tracker">Ingestor</span></button></div>
              <div class="settings-status-card"><span class="settings-status-label">Tastytrade</span><button type="button" class="pill sys-pill" id="pill-tasty"><span class="dot"></span><span id="txt-tasty">TT</span></button></div>
              <div class="settings-status-card"><span class="settings-status-label">Clock</span><div class="settings-clock" id="st-clock">–</div></div>
            </div>
          </section>

          <section class="settings-section settings-requires-status">
            <div class="settings-section-title">Services</div>
            <div class="settings-service-list">
              <div class="settings-service-row">
                <div><div class="settings-service-name">Market Ingestor</div><div class="settings-service-copy">Gmail poller for TradingView alerts. Runs during market hours only.</div></div>
                <button type="button" class="btn" id="btn-toggle-tracker" data-settings-action="toggleTracker">▶ Start</button>
              </div>
              <div class="settings-service-row">
                <div><div class="settings-service-name">Sync Alerts</div><div class="settings-service-copy">Pull the latest alert inbox and watch targets now.</div></div>
                <button type="button" class="btn secondary" data-settings-action="syncAlerts">🔄 Sync</button>
              </div>
              <button type="button" class="settings-service-row settings-service-button" data-settings-action="showSchwabInfo">
                <div><div class="settings-service-name">Schwab API</div><div class="settings-service-copy">Broker connection, quotes &amp; portfolio sync. Click for OAuth details.</div></div>
                <span class="pill" id="pill-schwab-modal"><span class="dot"></span><span id="txt-schwab-modal">Schwab API</span></span>
              </button>
            </div>
          </section>

          <section class="settings-section">
            <div style="display:flex; align-items:center; justify-content:space-between; gap:8px;">
              <div class="settings-section-title" style="margin-bottom:0;">API Costs</div>
              <button type="button" class="btn secondary" data-settings-action="refreshCosts" style="padding:2px 8px; font-size:11px;">Refresh</button>
            </div>
            <div class="settings-service-list" style="margin-top:8px;">
              <div class="settings-service-row">
                <div>
                  <div class="settings-service-name">Gemini Grounding</div>
                  <div class="settings-service-copy" id="cost-gemini-detail">Loading…</div>
                </div>
                <div style="display:flex; align-items:center; gap:6px;">
                  <span class="pill" id="cost-gemini-pill">–</span>
                  <a class="btn secondary" href="https://aistudio.google.com/billing" target="_blank" rel="noopener noreferrer" style="padding:2px 8px; font-size:11px;">Billing</a>
                </div>
              </div>
              <div class="settings-service-row">
                <div>
                  <div class="settings-service-name">OpenRouter</div>
                  <div class="settings-service-copy" id="cost-or-detail">Loading…</div>
                </div>
                <div style="display:flex; align-items:center; gap:6px;">
                  <span class="pill" id="cost-or-pill">–</span>
                  <a class="btn secondary" href="https://openrouter.ai/activity" target="_blank" rel="noopener noreferrer" style="padding:2px 8px; font-size:11px;">Activity</a>
                </div>
              </div>
            </div>
          </section>

          <section class="settings-section">
            <div class="settings-section-title">Appearance</div>
            <div class="settings-appearance-row">
              <div><div class="settings-service-name">Terminal theme</div><div class="settings-service-copy">Shared across every desk and report view.</div></div>
              <button type="button" class="btn secondary" id="btn-theme-toggle" data-settings-action="toggleTheme">☀️ Light</button>
            </div>
          </section>

          <section class="settings-section settings-standalone-only">
            <div class="settings-service-copy">Service controls live on the main operations desk.</div>
            <a class="btn secondary settings-ops-link" href="/logs">Open Ops &amp; diagnostics</a>
          </section>
        </div>
      </div>`;
  }

  function ensureSettingsModal() {
    let modal = document.getElementById('settings-modal');
    if (!modal) {
      modal = document.createElement('div');
      modal.id = 'settings-modal';
      modal.className = 'modal-overlay';
      modal.style.display = 'none';
      document.body.appendChild(modal);
    }
    if (!modal.dataset.shellBound) {
      modal.dataset.shellBound = '1';
      modal.addEventListener('click', (event) => {
        if (event.target === modal || event.target.closest('[data-settings-close]')) {
          window.AppSettings.close();
          return;
        }
        const actionEl = event.target.closest('[data-settings-action]');
        if (!actionEl) return;
        const action = actionEl.dataset.settingsAction;
        if (action === 'toggleTheme') {
          window.AppShell.toggleTheme();
          return;
        }
        if (action === 'refreshCosts') {
          window.AppSettings.loadCosts(true);
          return;
        }
        if (window.AppStatus && typeof window.AppStatus[action] === 'function') {
          window.AppStatus[action]();
        }
      });
    }
    modal.innerHTML = settingsMarkup();
    updateThemeControls(document.documentElement.getAttribute('data-theme') || 'light');
    return modal;
  }

  function ensureSettingsButton() {
    const header = document.querySelector('header');
    if (!header) return;

    let btn = document.getElementById('btn-settings');
    if (!btn) {
      btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'btn-settings';
      btn.className = 'btn secondary';
      btn.innerHTML = '⚙️';
      const headerThemeBtn = header.querySelector('#btn-header-theme, #btn-theme-toggle');
      const ribbon = document.getElementById('status-ribbon');
      if (ribbon) {
        ribbon.appendChild(btn);
      } else if (headerThemeBtn && headerThemeBtn.parentElement) {
        headerThemeBtn.parentElement.insertBefore(btn, headerThemeBtn.nextSibling);
      } else {
        (header.querySelector('.header-right') || header).appendChild(btn);
      }
    }
    btn.title = 'Settings, services & diagnostics';
    btn.setAttribute('aria-label', 'Open settings, services and diagnostics');
    btn.onclick = (event) => {
      event.preventDefault();
      window.AppSettings.toggle();
    };

    // Theme is a setting; it belongs inside the dedicated settings control, not as another header action.
    header.querySelectorAll('#btn-header-theme, #btn-theme-toggle').forEach((el) => {
      el.style.display = 'none';
    });
  }

  window.AppShell = {
    navItems: NAV_ITEMS,
    setTheme,
    initTheme,
    toggleTheme() {
      const current = document.documentElement.getAttribute('data-theme') || 'light';
      setTheme(current === 'light' ? 'dark' : 'light');
    },
    normalizeNavigation,
    ensureSettingsButton,
  };

  window.AppSettings = {
    _clockTimer: null,

    open() {
      const modal = ensureSettingsModal();
      const hasStatusController = Boolean(window.AppStatus && typeof window.AppStatus.updateStatus === 'function' && window.AppApi);
      modal.classList.toggle('settings-standalone', !hasStatusController);
      modal.style.display = 'flex';
      this._startClock();
      if (hasStatusController) window.AppStatus.updateStatus();
      this.loadCosts(false);
    },

    async loadCosts(refresh) {
      const gDetail = document.getElementById('cost-gemini-detail');
      const gPill = document.getElementById('cost-gemini-pill');
      const oDetail = document.getElementById('cost-or-detail');
      const oPill = document.getElementById('cost-or-pill');
      if (!gDetail || !oDetail) return;
      if (refresh) {
        gDetail.innerText = 'Refreshing…';
        oDetail.innerText = 'Refreshing…';
      }
      try {
        const res = await fetch(refresh ? '/api/costs?refresh=true' : '/api/costs');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const g = data.gemini || {};
        if (gPill) {
          gPill.innerText = `${g.count ?? 0} / ${g.monthly_cap ?? 5000}`;
          gPill.className = 'pill' + (g.spending_cap_exceeded ? ' red' : ((g.count || 0) >= (g.monthly_cap || 5000) * 0.8 ? ' amber' : ''));
        }
        gDetail.innerText = `${g.month || ''} • mode: ${g.mode || 'full'} • ${g.model || ''} • est. floor $${Number(g.est_floor_usd || 0).toFixed(2)}` + (g.spending_cap_exceeded ? ' • CAP HIT' : '');

        const o = data.openrouter || {};
        if (!o.configured) {
          if (oPill) { oPill.innerText = 'No key'; oPill.className = 'pill'; }
          oDetail.innerText = 'Not configured in env.';
        } else if (o.error && o.remaining_usd == null) {
          if (oPill) { oPill.innerText = 'Error'; oPill.className = 'pill amber'; }
          oDetail.innerText = o.error;
        } else {
          if (oPill) {
            oPill.innerText = o.remaining_usd != null ? `$${Number(o.remaining_usd).toFixed(2)} left` : 'Connected';
            oPill.className = 'pill' + (o.remaining_usd != null && o.remaining_usd < 5 ? ' amber' : '');
          }
          const parts = [];
          if (o.usage_monthly != null) parts.push(`month: $${Number(o.usage_monthly).toFixed(2)}`);
          if (o.total_usage != null) parts.push(`total used: $${Number(o.total_usage).toFixed(2)}`);
          if (o.total_credits != null) parts.push(`credits: $${Number(o.total_credits).toFixed(2)}`);
          if (o.key_limit != null) parts.push(`key limit: $${Number(o.key_limit).toFixed(2)}`);
          oDetail.innerText = parts.length ? parts.join(' • ') : 'Connected (check Activity for usage)';
        }
      } catch (e) {
        gDetail.innerText = 'Could not load costs.';
        oDetail.innerText = e.message || 'Unavailable';
      }
    },

    close() {
      const modal = document.getElementById('settings-modal');
      if (modal) modal.style.display = 'none';
      this._stopClock();
    },

    toggle() {
      const modal = document.getElementById('settings-modal');
      if (modal && modal.style.display !== 'none') this.close();
      else this.open();
    },

    _startClock() {
      if (this._clockTimer) return;
      const tick = () => {
        const el = document.getElementById('st-clock');
        if (el) el.innerText = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
      };
      tick();
      this._clockTimer = setInterval(tick, 1000);
    },

    _stopClock() {
      if (this._clockTimer) {
        clearInterval(this._clockTimer);
        this._clockTimer = null;
      }
    },

    // Kept for the status poller: the Schwab service row mirrors the compact status pill.
    _mirrorStatus() {
      const source = document.getElementById('txt-schwab');
      const target = document.getElementById('txt-schwab-modal');
      if (source && target) target.innerText = source.innerText;
    },
  };

  // Snapshot capture is rare; do not make every desk pay the html2canvas download up front.
  window.ensureHtml2Canvas = function () {
    if (typeof window.html2canvas === 'function') return Promise.resolve();
    if (window.__html2canvasPromise) return window.__html2canvasPromise;
    window.__html2canvasPromise = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = '/static/vendor/html2canvas-pro.min.js?v=123';
      script.onload = () => resolve();
      script.onerror = () => {
        window.__html2canvasPromise = null;
        reject(new Error('Could not load html2canvas'));
      };
      document.head.appendChild(script);
    });
    return window.__html2canvasPromise;
  };

  function boot() {
    initTheme();
    normalizeNavigation();
    ensureSettingsButton();
    if (!document.documentElement.dataset.shellEscBound) {
      document.documentElement.dataset.shellEscBound = '1';
      document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        const modal = document.getElementById('settings-modal');
        if (modal && modal.style.display !== 'none') window.AppSettings.close();
      });
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, { once: true });
  else boot();
})();
