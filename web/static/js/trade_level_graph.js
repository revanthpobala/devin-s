/**
 * web/static/js/trade_level_graph.js
 * 
 * Interactive Visual Trade Level Ladder, Profit/Loss Zone Graph & PnL Simulator.
 * Visualizes Deep Research Suggested Levels:
 *   - Entry Zone / Resting Limit
 *   - Tactical Stop Loss & Structural Invalidation Floor
 *   - Target 1 (Scale Trim 50%) & Target 2 (Runner)
 *   - Live Current Spot Price with real-time distance and status indicator
 *   - Profit Zone (Green) & Loss Zone (Red) with R-multiples
 *   - Interactive Share Size & P&L Calculator
 *   - Institutional Directives (Allocation, Options Menu, Invalidation, Gate Verification)
 */

(function () {
  'use strict';

  const TradeLevelGraph = {
    // -------------------------------------------------------------------------
    // 1. DATA EXTRACTION & REGEX FALLBACK
    // -------------------------------------------------------------------------
    parsePlan(data) {
      if (!data) return null;

      const ticker = (data.ticker || 'STOCK').toUpperCase();
      const livePrice = Number(data.live_price || data.spot_price || 0);
      const spotPrice = Number(data.spot_price || data.live_price || 0);
      const wl = data.watch_levels || {};
      const sp = wl.shares_plan || {};
      const op = wl.options_plan || {};
      const inv = wl.invalidation || {};

      // Candidate text sources for regex fallback
      const textSources = [
        data.arbitration_md || '',
        data.summary_md || '',
        data.local_dossier_md || '',
        data.independent_md || ''
      ].join('\n\n');

      // Helper regex extractor
      const matchNum = (regexes) => {
        for (const re of regexes) {
          const m = textSources.match(re);
          if (m && m[1]) {
            const val = parseFloat(m[1].replace(/,/g, ''));
            if (!isNaN(val) && val > 0) return val;
          }
        }
        return null;
      };

      const matchStr = (regexes) => {
        for (const re of regexes) {
          const m = textSources.match(re);
          if (m && m[1]) return m[1].trim();
        }
        return '';
      };

      // Extract Entry
      let entryLow = sp.entry_zone_low ? Number(sp.entry_zone_low) : null;
      let entryHigh = sp.entry_zone_high ? Number(sp.entry_zone_high) : null;
      if (!entryLow || entryLow <= 0) entryLow = null;
      if (!entryHigh || entryHigh <= 0) entryHigh = null;
      // MANAGE / NO_ENTRY dossiers carry no new entry: never regex-scrape prose or fall back to
      // spot, which used to draw a fake GTC buy limit at the live price on a HOLD position.
      const wlKind = String(wl.kind || '').toUpperCase();
      const noEntry = String(sp.entry_type || '').toUpperCase() === 'NO_ENTRY'
        || (entryLow == null && entryHigh == null && (wlKind === 'MANAGE' || wlKind === 'NONE'));
      if (!noEntry && !entryLow && !entryHigh) {
        if (sp.entry_max && Number(sp.entry_max) > 0) {
          entryLow = Number(sp.entry_max);
          entryHigh = Number(sp.entry_max);
        } else {
          const parsedLimit = matchNum([
            /Resting\s+(?:GTC\s+)?Limit\s*@\s*\$?([0-9,.]+)/i,
            /Limit\s*(?:entry)?\s*@\s*\$?([0-9,.]+)/i,
            /Entry\s*(?:Zone|Limit)?\s*:\s*\$?([0-9,.]+)\s*[–\-]\s*\$?([0-9,.]+)/i,
            /Entry\s*(?:Zone|Limit)?\s*:\s*\$?([0-9,.]+)/i
          ]);
          if (parsedLimit) {
            entryLow = parsedLimit;
            entryHigh = parsedLimit;
          }
        }
      }
      if (!noEntry) {
        if (!entryLow && entryHigh) entryLow = entryHigh;
        if (!entryHigh && entryLow) entryHigh = entryLow;
      }

      // Extract Tactical Stop
      let stop = sp.tactical_stop ? Number(sp.tactical_stop) : (inv.price_level ? Number(inv.price_level) : null);
      if (!stop) {
        stop = matchNum([
          /Tactical\s*Stop\s*(?:Loss)?\s*:\s*(?:Daily\s*close\s*below\s*)?\$?([0-9,.]+)/i,
          /Stop\s*(?:Loss)?\s*:\s*(?:Daily\s*close\s*below\s*)?\$?([0-9,.]+)/i,
          /invalidation\s*(?:below|at)?\s*\$?([0-9,.]+)/i
        ]);
      }

      // Extract Target 1 & Target 2
      let t1 = sp.target_1 ? Number(sp.target_1) : null;
      let t2 = sp.target_2 ? Number(sp.target_2) : null;
      if (!t1) {
        t1 = matchNum([
          /Target\s*1\s*:\s*\$?([0-9,.]+)/i,
          /T1\s*:\s*\$?([0-9,.]+)/i,
          /Target\s*:\s*\$?([0-9,.]+)/i
        ]);
      }
      if (!t2) {
        t2 = matchNum([
          /Target\s*2\s*:\s*\$?([0-9,.]+)/i,
          /T2\s*:\s*\$?([0-9,.]+)/i
        ]);
      }

      // Extract Breakout Level (if any)
      let breakout = sp.breakout_level ? Number(sp.breakout_level) : null;
      if (!breakout) {
        breakout = matchNum([
          /Breakout\s*(?:Level|Trigger)?\s*:\s*\$?([0-9,.]+)/i
        ]);
      }

      // If we don't have entry or stop, we cannot render a valid trade plan chart
      if (!entryHigh && !entryLow && !stop) {
        return null;
      }

      const side = (sp.side || wl.side || 'LONG').toUpperCase();
      const entryType = (sp.entry_type || '').toUpperCase();
      const isLong = side !== 'SHORT';
      const entryPrice = noEntry ? null : ((isLong ? (entryHigh || entryLow) : (entryLow || entryHigh)) || spotPrice);

      // Mathematical Risk & Reward Calculations
      const riskPerShare = entryPrice ? (isLong ? (entryPrice - (stop || (entryPrice * 0.95))) : ((stop || (entryPrice * 1.05)) - entryPrice)) : 0;
      const riskValid = riskPerShare > 0;
      const riskPct = riskValid ? (riskPerShare / entryPrice) * 100 : 0;

      const reward1PerShare = (t1 && entryPrice) ? (isLong ? (t1 - entryPrice) : (entryPrice - t1)) : 0;
      const reward1Pct = (t1 && entryPrice) ? (reward1PerShare / entryPrice) * 100 : 0;
      const rr1 = (riskValid && reward1PerShare > 0) ? (reward1PerShare / riskPerShare) : null;

      const reward2PerShare = (t2 && entryPrice) ? (isLong ? (t2 - entryPrice) : (entryPrice - t2)) : 0;
      const reward2Pct = (t2 && entryPrice) ? (reward2PerShare / entryPrice) * 100 : 0;
      const rr2 = (riskValid && reward2PerShare > 0) ? (reward2PerShare / riskPerShare) : null;

      // Extract Level Gate Rejection
      let levelGateRejected = Boolean(wl.level_gate_rejected || textSources.includes('LEVEL GATE REJECTED'));
      let gateReasons = wl.gate_reasons || [];
      if (!gateReasons.length && textSources.includes('LEVEL GATE REJECTED')) {
        const mGate = textSources.match(/(?:🛑\s*)?LEVEL\s*GATE\s*REJECTED:\s*([^\n]+)/i);
        if (mGate && mGate[1]) {
          gateReasons = [mGate[1].trim()];
        }
      }

      // Extract Allocation
      let allocation = levelGateRejected
        ? '0% — Level Gate Rejected (Reference Only)'
        : (noEntry
          ? 'Manage Existing Position Only (0% Fresh Capital)'
          : (matchStr([
            /Allocation\s*:\s*([≤<]?\s*\d+%[^\n\.]*)/i,
            /Position\s*Sizing\s*:\s*([^\n\.]+)/i
          ]) || '≤25% (Standard defined-risk)'));

      // Extract Options Directive
      let optionsDirective = op.summary || matchStr([
        /Options\s*Directives\s*(?:\([^)]*\))?\s*:\s*([^\n]+)/i,
        /Options\s*Strategy\s*:\s*([^\n]+)/i
      ]) || 'NONE across all tiers. Shares provide superior R:R at the floor limit.';

      // Extract Invalidation Rule
      let invalidationRule = inv.condition ? `${inv.condition} (${stop ? '$' + stop.toFixed(2) : '--'})` : matchStr([
        /The\s*ONE\s*Thing\s*Invalidation\s*:\s*([^\n]+)/i,
        /Invalidation\s*Rule\s*:\s*([^\n]+)/i
      ]) || (stop ? `Daily close beyond tactical stop $${stop.toFixed(2)}` : 'Structural breakdown beyond invalidation level');

      // Live Spot Status relative to Entry Zone
      let liveStatus = 'STALKING';
      let liveDiff = 0;
      let liveDiffPct = 0;
      let liveStatusColor = '#f59e0b';
      let liveStatusBadge = '⏳ STALKING';

      if (noEntry) {
        liveStatus = 'NO_ENTRY';
        liveStatusBadge = '⛔ NO NEW ENTRY AT SPOT';
        liveStatusColor = '#94a3b8';
      } else if (livePrice && entryPrice) {
        liveDiff = livePrice - entryPrice;
        liveDiffPct = (liveDiff / entryPrice) * 100;
        const moveToEntryPct = ((entryPrice - livePrice) / livePrice) * 100;

        if (isLong) {
          if (stop && livePrice <= stop) {
            liveStatus = 'STOPPED';
            liveStatusBadge = '🛑 STOPPED OUT';
            liveStatusColor = '#f43f5e';
          } else if (t2 && livePrice >= t2) {
            liveStatus = 'TARGET_2_HIT';
            liveStatusBadge = `🏁 TARGET 2 HIT (+${reward2Pct.toFixed(1)}%)`;
            liveStatusColor = '#10b981';
          } else if (t1 && livePrice >= t1) {
            liveStatus = 'TARGET_1_HIT';
            liveStatusBadge = `🏁 TARGET 1 HIT (+${reward1Pct.toFixed(1)}%)`;
            liveStatusColor = '#10b981';
          } else if (entryLow && livePrice >= (entryLow * 0.998) && livePrice <= (entryHigh * 1.002)) {
            liveStatus = 'IN_ZONE';
            liveStatusBadge = '🎯 IN ENTRY ZONE (FILLABLE)';
            liveStatusColor = '#06b6d4';
          } else if (livePrice > entryHigh) {
            liveStatus = 'ABOVE_ENTRY';
            liveStatusBadge = `⏳ STALKING (Pullback: -$${Math.abs(liveDiff).toFixed(2)} / -${Math.abs(moveToEntryPct).toFixed(1)}%)`;
            liveStatusColor = '#f59e0b';
          } else {
            liveStatus = 'UNDER_ENTRY';
            liveStatusBadge = '🎯 IN ENTRY ZONE (DEEP PULLBACK)';
            liveStatusColor = '#06b6d4';
          }
        } else {
          // SHORT: stop is ABOVE the entry, targets BELOW; a rally into the zone is the fill.
          if (stop && livePrice >= stop) {
            liveStatus = 'STOPPED';
            liveStatusBadge = '🛑 STOPPED OUT';
            liveStatusColor = '#f43f5e';
          } else if (t2 && livePrice <= t2) {
            liveStatus = 'TARGET_2_HIT';
            liveStatusBadge = `🏁 TARGET 2 HIT (+${reward2Pct.toFixed(1)}%)`;
            liveStatusColor = '#10b981';
          } else if (t1 && livePrice <= t1) {
            liveStatus = 'TARGET_1_HIT';
            liveStatusBadge = `🏁 TARGET 1 HIT (+${reward1Pct.toFixed(1)}%)`;
            liveStatusColor = '#10b981';
          } else if (entryLow && livePrice >= (entryLow * 0.998) && livePrice <= (entryHigh * 1.002)) {
            liveStatus = 'IN_ZONE';
            liveStatusBadge = '🎯 IN SHORT ZONE (FILLABLE)';
            liveStatusColor = '#06b6d4';
          } else if (livePrice < entryLow) {
            liveStatus = 'BELOW_ENTRY';
            liveStatusBadge = `⏳ STALKING (Rally: +$${Math.abs(liveDiff).toFixed(2)} / +${Math.abs(moveToEntryPct).toFixed(1)}%)`;
            liveStatusColor = '#f59e0b';
          } else {
            liveStatus = 'ABOVE_ENTRY';
            liveStatusBadge = '⚠️ PRICE ABOVE SHORT ZONE (CHASE RISK)';
            liveStatusColor = '#f43f5e';
          }
        }
      }

      return {
        ticker,
        side,
        entryType,
        noEntry,
        isLong,
        livePrice,
        spotPrice,
        entryPrice,
        entryLow,
        entryHigh,
        stop,
        t1,
        t2,
        breakout,
        riskPerShare,
        riskPct,
        reward1PerShare,
        reward1Pct,
        rr1,
        reward2PerShare,
        reward2Pct,
        rr2,
        levelGateRejected,
        gateReasons,
        allocation,
        optionsDirective,
        invalidationRule,
        liveStatus,
        liveDiff,
        liveDiffPct,
        liveStatusColor,
        liveStatusBadge
      };
    },

    // -------------------------------------------------------------------------
    // 2. SVG CHART GENERATOR
    // -------------------------------------------------------------------------
    generateSvgChart(plan, defaultShares = 100) {
      if (!plan) return '';

      const W = 880;
      const H = 340;
      const padding = { top: 32, bottom: 32, left: 90, right: 290 };
      const chartH = H - padding.top - padding.bottom;
      const chartW = W - padding.left - padding.right;

      // Determine price scale boundaries with safety buffer
      const prices = [plan.stop, plan.entryLow, plan.entryHigh, plan.t1, plan.t2, plan.livePrice].filter(p => p && p > 0);
      if (prices.length < 2) return '';

      let minP = Math.min(...prices);
      let maxP = Math.max(...prices);
      const span = maxP - minP || 1.0;
      minP -= span * 0.08;
      maxP += span * 0.08;

      const getY = (p) => {
        if (!p) return H / 2;
        const normalized = (p - minP) / (maxP - minP);
        return padding.top + chartH * (1 - Math.max(0, Math.min(1, normalized)));
      };

      const yEntry = plan.entryPrice ? getY(plan.entryPrice) : null;
      const yStop = plan.stop ? getY(plan.stop) : null;
      const yT1 = plan.t1 ? getY(plan.t1) : null;
      const yT2 = plan.t2 ? getY(plan.t2) : null;
      const yLive = plan.livePrice ? getY(plan.livePrice) : null;

      // Prevent vertical collisions on right-side 28px callout badges & left-axis dollar labels
      // (e.g. SPCX T1 $144.92 vs T2 $147.60 sitting 14px apart).
      const resolveVerticalSpacing = (items, minGap, minY, maxY) => {
        const sorted = items.filter(it => it.y != null).map(it => ({ ...it, ry: it.y })).sort((a, b) => a.y - b.y);
        for (let i = 1; i < sorted.length; i++) {
          if (sorted[i].ry - sorted[i - 1].ry < minGap) sorted[i].ry = sorted[i - 1].ry + minGap;
        }
        if (sorted.length && sorted[sorted.length - 1].ry > maxY) {
          sorted[sorted.length - 1].ry = maxY;
          for (let i = sorted.length - 2; i >= 0; i--) {
            if (sorted[i + 1].ry - sorted[i].ry < minGap) sorted[i].ry = sorted[i + 1].ry - minGap;
          }
        }
        if (sorted.length && sorted[0].ry < minY) {
          sorted[0].ry = minY;
          for (let i = 1; i < sorted.length; i++) {
            if (sorted[i].ry - sorted[i - 1].ry < minGap) sorted[i].ry = sorted[i - 1].ry + minGap;
          }
        }
        const out = {};
        sorted.forEach(it => { out[it.k] = it.ry; });
        return out;
      };
      const bY = resolveVerticalSpacing(
        [{ k: 't2', y: yT2 }, { k: 't1', y: yT1 }, { k: 'entry', y: yEntry }, { k: 'stop', y: yStop }],
        32, 18, H - 18
      );
      const lY = resolveVerticalSpacing(
        [{ k: 't2', y: yT2 }, { k: 't1', y: yT1 }, { k: 'entry', y: yEntry }, { k: 'stop', y: yStop }],
        15, 14, H - 10
      );
      const leaderLine = (yTrue, yBadge, color) => (yTrue != null && yBadge != null && Math.abs(yBadge - yTrue) > 2)
        ? `<polyline points="${W - padding.right + 12},${yTrue} ${W - padding.right + 16},${yBadge}" fill="none" stroke="${color}" stroke-width="1.2" stroke-dasharray="2,2" opacity="0.8" />`
        : '';

      // Color Tokens
      const greenFill = 'rgba(16, 185, 129, 0.14)';
      const greenFill2 = 'rgba(16, 185, 129, 0.24)';
      const redFill = 'rgba(244, 63, 94, 0.16)';
      const cyanFill = 'rgba(6, 182, 212, 0.20)';

      return `
        <svg viewBox="0 0 ${W} ${H}" class="trade-level-svg" style="width:100%; height:auto; display:block; font-family:'Inter',sans-serif; user-select:none;">
          <defs>
            <linearGradient id="profitGrad1" x1="0%" y1="100%" x2="0%" y2="0%">
              <stop offset="0%" stop-color="rgba(16, 185, 129, 0.05)" />
              <stop offset="100%" stop-color="rgba(16, 185, 129, 0.22)" />
            </linearGradient>
            <linearGradient id="profitGrad2" x1="0%" y1="100%" x2="0%" y2="0%">
              <stop offset="0%" stop-color="rgba(16, 185, 129, 0.18)" />
              <stop offset="100%" stop-color="rgba(16, 185, 129, 0.32)" />
            </linearGradient>
            <linearGradient id="lossGrad" x1="0%" y1="0%" x2="0%" y2="100%">
              <stop offset="0%" stop-color="rgba(244, 63, 94, 0.05)" />
              <stop offset="100%" stop-color="rgba(244, 63, 94, 0.24)" />
            </linearGradient>
            <linearGradient id="entryGrad" x1="0%" y1="0%" x2="100%" y2="0%">
              <stop offset="0%" stop-color="rgba(6, 182, 212, 0.15)" />
              <stop offset="100%" stop-color="rgba(6, 182, 212, 0.35)" />
            </linearGradient>
            <filter id="glow-gold" x="-20%" y="-20%" width="140%" height="140%">
              <feGaussianBlur stdDeviation="3" result="blur" />
              <feComposite in="SourceGraphic" in2="blur" operator="over" />
            </filter>
            <filter id="glow-cyan" x="-20%" y="-20%" width="140%" height="140%">
              <feGaussianBlur stdDeviation="2.5" result="blur" />
              <feComposite in="SourceGraphic" in2="blur" operator="over" />
            </filter>
          </defs>

          <!-- Outer Background Box -->
          <rect x="0" y="0" width="${W}" height="${H}" rx="8" fill="var(--bg-surface, #0c1220)" stroke="var(--border, #334866)" stroke-width="1" />

          <!-- Vertical Price Scale Axis Line -->
          <line x1="${padding.left}" y1="${padding.top}" x2="${padding.left}" y2="${H - padding.bottom}" stroke="var(--border, #334866)" stroke-width="1.5" />

          <!-- ================= SHADED ZONES ================= -->
          ${yT1 && yEntry ? `
            <!-- Primary Profit Zone (Entry to T1) -->
            <rect x="${padding.left}" y="${Math.min(yEntry, yT1)}" width="${chartW}" height="${Math.abs(yEntry - yT1)}" fill="url(#profitGrad1)" />
            <line x1="${padding.left}" y1="${yT1}" x2="${padding.left + chartW}" y2="${yT1}" stroke="#10b981" stroke-width="2" stroke-dasharray="4,3" opacity="0.8" />
            <text x="${padding.left + 14}" y="${Math.min(yEntry, yT1) + Math.abs(yEntry - yT1) / 2 + 4}" fill="#10b981" font-size="11" font-weight="800" opacity="0.85" letter-spacing="0.5">
              PROFIT ZONE 1 (T1: +${plan.reward1Pct.toFixed(1)}% · ${plan.rr1 ? plan.rr1.toFixed(2) + 'R' : '--'})
            </text>
          ` : ''}

          ${yT2 && yT1 && yEntry ? `
            <!-- Extended Runner Zone (T1 to T2) -->
            <rect x="${padding.left}" y="${Math.min(yT1, yT2)}" width="${chartW}" height="${Math.abs(yT1 - yT2)}" fill="url(#profitGrad2)" />
            <line x1="${padding.left}" y1="${yT2}" x2="${padding.left + chartW}" y2="${yT2}" stroke="#059669" stroke-width="2" stroke-dasharray="2,2" opacity="0.9" />
            ${Math.abs(yT1 - yT2) >= 20 ? `<text x="${padding.left + 14}" y="${Math.min(yT1, yT2) + Math.abs(yT1 - yT2) / 2 + 4}" fill="#34d399" font-size="10.5" font-weight="800" opacity="0.9" letter-spacing="0.5">
              EXTENDED RUNNER ZONE (T2: +${plan.reward2Pct.toFixed(1)}% · ${plan.rr2 ? plan.rr2.toFixed(2) + 'R' : '--'})
            </text>` : ''}
          ` : ''}

          <!-- Risk / Loss Zone (Entry down to Stop) -->
          ${yStop && yEntry ? `
          <rect x="${padding.left}" y="${Math.min(yEntry, yStop)}" width="${chartW}" height="${Math.abs(yStop - yEntry)}" fill="url(#lossGrad)" />
          <text x="${padding.left + 14}" y="${Math.min(yEntry, yStop) + Math.abs(yStop - yEntry) / 2 + 4}" fill="#f43f5e" font-size="11" font-weight="800" opacity="0.85" letter-spacing="0.5">
            DEFINED RISK ZONE (-${plan.riskPct.toFixed(1)}% · -1.00R MAX LOSS)
          </text>
          ` : ''}

          <!-- ================= LEVEL HORIZONTAL LINES ================= -->

          <!-- Tactical Stop Line -->
          ${yStop ? `<line x1="${padding.left - 8}" y1="${yStop}" x2="${W - padding.right + 12}" y2="${yStop}" stroke="#f43f5e" stroke-width="2.5" />` : ''}

          <!-- Entry Zone / Limit Line -->
          ${yEntry ? `<line x1="${padding.left - 8}" y1="${yEntry}" x2="${W - padding.right + 12}" y2="${yEntry}" stroke="#06b6d4" stroke-width="2.5" filter="url(#glow-cyan)" />` : ''}

          <!-- Target 1 Line -->
          ${yT1 ? `<line x1="${padding.left - 8}" y1="${yT1}" x2="${W - padding.right + 12}" y2="${yT1}" stroke="#10b981" stroke-width="2.5" />` : ''}

          <!-- Target 2 Line -->
          ${yT2 ? `<line x1="${padding.left - 8}" y1="${yT2}" x2="${W - padding.right + 12}" y2="${yT2}" stroke="#059669" stroke-width="2.5" />` : ''}

          <!-- ================= PRICE AXIS LABELS (LEFT) ================= -->
          ${yT2 ? `
            <text x="${padding.left - 12}" y="${lY.t2 + 4}" fill="#10b981" font-size="12" font-family="'JetBrains Mono',monospace" font-weight="800" text-anchor="end">
              $${plan.t2.toFixed(2)}
            </text>
          ` : ''}

          ${yT1 ? `
            <text x="${padding.left - 12}" y="${lY.t1 + 4}" fill="#10b981" font-size="12" font-family="'JetBrains Mono',monospace" font-weight="800" text-anchor="end">
              $${plan.t1.toFixed(2)}
            </text>
          ` : ''}

          ${yEntry ? `
          <text x="${padding.left - 12}" y="${lY.entry + 4}" fill="#06b6d4" font-size="12" font-family="'JetBrains Mono',monospace" font-weight="800" text-anchor="end">
            $${plan.entryPrice.toFixed(2)}
          </text>
          ` : ''}

          ${yStop ? `
          <text x="${padding.left - 12}" y="${lY.stop + 4}" fill="#f43f5e" font-size="12" font-family="'JetBrains Mono',monospace" font-weight="800" text-anchor="end">
            $${plan.stop.toFixed(2)}
          </text>
          ` : ''}

          <!-- ================= CALLOUT BADGES (RIGHT) ================= -->

          <!-- Target 2 Badge -->
          ${yT2 ? `
            ${leaderLine(yT2, bY.t2, '#10b981')}
            <g transform="translate(${W - padding.right + 16}, ${bY.t2 - 14})">
              <rect width="254" height="28" rx="5" fill="rgba(16, 185, 129, 0.16)" stroke="#10b981" stroke-width="1.2" />
              <text x="8" y="18" fill="#10b981" font-size="11.5" font-weight="800">
                🚀 TARGET 2: $${plan.t2.toFixed(2)}
              </text>
              <text x="246" y="18" fill="#34d399" font-size="11" font-family="'JetBrains Mono',monospace" font-weight="700" text-anchor="end">
                ${plan.noEntry ? '—' : `+${plan.reward2Pct.toFixed(1)}% · ${plan.rr2 ? '+' + plan.rr2.toFixed(1) + 'R' : ''}`}
              </text>
            </g>
          ` : ''}

          <!-- Target 1 Badge -->
          ${yT1 ? `
            ${leaderLine(yT1, bY.t1, '#10b981')}
            <g transform="translate(${W - padding.right + 16}, ${bY.t1 - 14})">
              <rect width="254" height="28" rx="5" fill="rgba(16, 185, 129, 0.20)" stroke="#10b981" stroke-width="1.5" />
              <text x="8" y="18" fill="#10b981" font-size="11.5" font-weight="800">
                🏁 TARGET 1: $${plan.t1.toFixed(2)}
              </text>
              <text x="246" y="18" fill="#10b981" font-size="11" font-family="'JetBrains Mono',monospace" font-weight="700" text-anchor="end">
                ${plan.noEntry ? '—' : `+${plan.reward1Pct.toFixed(1)}% · ${plan.rr1 ? '+' + plan.rr1.toFixed(2) + 'R' : ''}`}
              </text>
            </g>
          ` : ''}

          <!-- Entry Badge -->
          ${yEntry ? `
            ${leaderLine(yEntry, bY.entry, '#06b6d4')}
            <g transform="translate(${W - padding.right + 16}, ${bY.entry - 14})">
            <rect width="254" height="28" rx="5" fill="rgba(6, 182, 212, 0.18)" stroke="#06b6d4" stroke-width="1.5" />
            <text x="8" y="18" fill="#06b6d4" font-size="11.5" font-weight="800">
              🎯 GTC LIMIT: $${plan.entryPrice.toFixed(2)}
            </text>
            <text x="246" y="18" fill="#38bdf8" font-size="11" font-family="'JetBrains Mono',monospace" font-weight="700" text-anchor="end">
              0.00R Basis
            </text>
          </g>` : ''}

          <!-- Tactical Stop Badge -->
          ${yStop ? `
          ${leaderLine(yStop, bY.stop, '#f43f5e')}
          <g transform="translate(${W - padding.right + 16}, ${bY.stop - 14})">
            <rect width="254" height="28" rx="5" fill="rgba(244, 63, 94, 0.18)" stroke="#f43f5e" stroke-width="1.5" />
            <text x="8" y="18" fill="#f43f5e" font-size="11.5" font-weight="800">
              🛑 STOP: $${plan.stop.toFixed(2)}
            </text>
            <text x="246" y="18" fill="#fb7185" font-size="11" font-family="'JetBrains Mono',monospace" font-weight="700" text-anchor="end">
              ${plan.noEntry ? 'protective exit' : `-${plan.riskPct.toFixed(1)}% · -1.00R`}
            </text>
          </g>
          ` : ''}

          <!-- ================= LIVE SPOT MARKER ================= -->
          ${yLive ? `
            <g>
              <!-- Live Line -->
              <line x1="${padding.left - 12}" y1="${yLive}" x2="${W - padding.right + 12}" y2="${yLive}" stroke="#f59e0b" stroke-width="2" stroke-dasharray="6,4" filter="url(#glow-gold)" />
              
              <!-- Left Axis Price -->
              <rect x="6" y="${yLive - 10}" width="74" height="20" rx="3" fill="#f59e0b" />
              <text x="43" y="${yLive + 4}" fill="#000" font-size="11" font-family="'JetBrains Mono',monospace" font-weight="800" text-anchor="middle">
                $${plan.livePrice.toFixed(2)}
              </text>

              <!-- Live Pulse Dot -->
              <circle cx="${padding.left + chartW - 210}" cy="${yLive}" r="5" fill="#f59e0b" />
              <circle cx="${padding.left + chartW - 210}" cy="${yLive}" r="9" fill="none" stroke="#f59e0b" stroke-width="1.5" opacity="0.6">
                <animate attributeName="r" values="6;12;6" dur="2s" repeatCount="indefinite"/>
                <animate attributeName="opacity" values="0.8;0;0.8" dur="2s" repeatCount="indefinite"/>
              </circle>

              <!-- Live Badge (Floating right-side of chart canvas, away from left zone labels) -->
              <g transform="translate(${padding.left + chartW - 196}, ${yLive - 11})">
                <rect width="186" height="22" rx="4" fill="rgba(15, 23, 42, 0.90)" stroke="#f59e0b" stroke-width="1.2" />
                <text x="8" y="15" fill="#f59e0b" font-size="10.5" font-weight="800">
                  ⚡ LIVE SPOT: $${plan.livePrice.toFixed(2)}
                </text>
                <text x="178" y="15" fill="${plan.liveDiff >= 0 ? '#10b981' : '#f43f5e'}" font-size="10" font-family="'JetBrains Mono',monospace" font-weight="700" text-anchor="end">
                  ${plan.noEntry ? '' : `${plan.liveDiff >= 0 ? '+' : ''}${plan.liveDiffPct.toFixed(1)}%`}
                </text>
              </g>
            </g>
          ` : ''}

        </svg>
      `;
    },

    // -------------------------------------------------------------------------
    // 3. COMPLETE HTML RENDERER WITH SIMULATOR & DIRECTIVES
    // -------------------------------------------------------------------------
    renderLevelGraphHtml(data, options = {}) {
      const plan = this.parsePlan(data);
      if (!plan) {
        return `
          <div style="padding:24px; background:var(--bg-subtle, #131d31); border:1px dashed var(--border, #334866); border-radius:8px; text-align:center; color:var(--text-muted, #94a3b8);">
            <div style="font-size:24px; margin-bottom:8px;">📊</div>
            <div style="font-weight:700; font-size:13px;">No Visual Trade Levels Available</div>
            <div style="font-size:11.5px; margin-top:4px;">Structured Entry, Stop, and Targets have not been registered yet for this report.</div>
          </div>
        `;
      }

      const defaultShares = options.defaultShares || 100;
      const uid = 'tlg_' + Math.random().toString(36).substring(2, 8);

      // Dollar P&L values based on default shares
      const maxLossDollars = plan.riskPerShare * defaultShares;
      const t1GainDollars = plan.reward1PerShare * defaultShares;
      const t2GainDollars = plan.reward2PerShare * defaultShares;

      const svgChartHtml = this.generateSvgChart(plan, defaultShares);

      return `
        <div class="trade-level-visualizer-card" id="${uid}" data-ticker="${plan.ticker}" data-side="${plan.side}" data-no-entry="${plan.noEntry ? '1' : '0'}" data-entry="${plan.entryPrice || 0}" data-stop="${plan.stop || 0}" data-t1="${plan.t1 || 0}" data-t2="${plan.t2 || 0}" data-live="${plan.livePrice || plan.spotPrice || plan.entryPrice || 0}" style="background:var(--bg-card, #10192b); border:1px solid var(--border, #334866); border-radius:10px; padding:18px; margin-bottom:20px; box-shadow:0 4px 20px rgba(0,0,0,0.25);">
          
          <!-- Header Bar -->
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:14px; padding-bottom:12px; border-bottom:1px solid var(--border, #334866);">
            <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
              <span style="font-size:16px; font-weight:900; font-family:'Outfit',sans-serif; color:var(--text-main, #f8fafc); letter-spacing:0.5px;">
                📊 $${plan.ticker} SUGGESTED TRADE LEVELS &amp; P&amp;L MAP
              </span>
              <span class="pill" style="font-size:11px; font-weight:800; background:rgba(6, 182, 212, 0.15); color:var(--cyan, #06b6d4); border:1px solid rgba(6, 182, 212, 0.35); padding:2px 8px;">
                ${plan.noEntry ? 'MANAGE — NO NEW ENTRY' : (plan.entryType === 'NO_ENTRY' ? 'PULLBACK ONLY (NO CHASE)' : (plan.side + ' ' + (plan.entryType || 'LIMIT')))}
              </span>
              <span class="pill" style="font-size:11px; font-weight:800; background:rgba(245, 158, 11, 0.15); color:${plan.liveStatusColor}; border:1px solid ${plan.liveStatusColor}55; padding:2px 8px;">
                ${plan.liveStatusBadge}
              </span>
              ${plan.levelGateRejected ? `
                <span class="pill" style="font-size:11px; font-weight:800; background:rgba(244, 63, 94, 0.15); color:var(--rose, #f43f5e); border:1px solid rgba(244, 63, 94, 0.4); padding:2px 8px;">
                  🛑 LEVEL GATE REJECTED
                </span>
              ` : (plan.entryType === 'NO_ENTRY' ? `
                <span class="pill" style="font-size:11px; font-weight:800; background:rgba(6, 182, 212, 0.15); color:var(--cyan, #06b6d4); border:1px solid rgba(6, 182, 212, 0.4); padding:2px 8px;">
                  🛡️ CAPITAL PRESERVED
                </span>
              ` : `
                <span class="pill" style="font-size:11px; font-weight:800; background:rgba(16, 185, 129, 0.15); color:var(--emerald, #10b981); border:1px solid rgba(16, 185, 129, 0.4); padding:2px 8px;">
                  ✅ GEOMETRY VERIFIED
                </span>
              `)}
            </div>

            <!-- View Switcher & Share Sizing Pill Buttons -->
            <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
              <!-- View Switcher -->
              <div class="tlg-mode-selector" style="display:inline-flex; background:var(--bg-subtle, #131d31); border:1px solid var(--border, #334866); border-radius:6px; padding:2px;">
                <button type="button" class="tlg-mode-btn active" data-mode="ladder" style="padding:2px 8px; font-size:10.5px; font-weight:800; border:none; background:var(--cyan, #06b6d4); color:#fff; border-radius:4px; cursor:pointer;">📊 P&amp;L Ladder</button>
                <button type="button" class="tlg-mode-btn" data-mode="chart" style="padding:2px 8px; font-size:10.5px; font-weight:700; border:none; background:transparent; color:var(--text-main); cursor:pointer;">📈 Interactive Chart</button>
                <button type="button" class="tlg-mode-btn" data-mode="darkpool" style="padding:2px 8px; font-size:10.5px; font-weight:700; border:none; background:transparent; color:var(--text-main); cursor:pointer;">🟣 Dark Pool</button>
              </div>

              <!-- Share Sizing -->
              <div style="display:${plan.noEntry ? 'none' : 'flex'}; align-items:center; gap:6px;">
                <span style="font-size:11px; font-weight:700; color:var(--text-muted, #94a3b8); text-transform:uppercase;">Shares:</span>
                <div class="tlg-shares-selector" style="display:inline-flex; background:var(--bg-subtle, #131d31); border:1px solid var(--border, #334866); border-radius:6px; padding:2px;">
                  <button type="button" class="tlg-size-btn" data-shares="50" style="padding:2px 8px; font-size:10.5px; font-weight:700; border:none; background:transparent; color:var(--text-main); cursor:pointer;">50</button>
                  <button type="button" class="tlg-size-btn active" data-shares="100" style="padding:2px 8px; font-size:10.5px; font-weight:800; border:none; background:var(--cyan, #06b6d4); color:#fff; border-radius:4px; cursor:pointer;">100</button>
                  <button type="button" class="tlg-size-btn" data-shares="200" style="padding:2px 8px; font-size:10.5px; font-weight:700; border:none; background:transparent; color:var(--text-main); cursor:pointer;">200</button>
                  <button type="button" class="tlg-size-btn" data-shares="500" style="padding:2px 8px; font-size:10.5px; font-weight:700; border:none; background:transparent; color:var(--text-main); cursor:pointer;">500</button>
                </div>
              </div>
            </div>
          </div>

          <!-- LEVEL GATE REJECTION ALERT (IF APPLICABLE) -->
          ${plan.levelGateRejected ? `
            <div style="background:rgba(244, 63, 94, 0.08); border:1px solid rgba(244, 63, 94, 0.4); border-radius:6px; padding:10px 14px; margin-bottom:14px; display:flex; align-items:flex-start; gap:10px;">
              <span style="font-size:18px; flex-shrink:0; line-height:1;">🛑</span>
              <div style="font-size:11.5px; line-height:1.45;">
                <div style="font-weight:800; color:var(--rose, #f43f5e); margin-bottom:2px;">
                  LEVEL GATE REJECTED (Display Only — Levels Not Persisted to Live Stalking DB)
                </div>
                <div style="color:var(--text-main, #f8fafc); font-family:var(--font-mono, monospace); font-size:11px;">
                  ${plan.gateReasons.join('; ') || 'Target 1 exceeds expected move ceiling or pine drift threshold.'}
                </div>
              </div>
            </div>
          ` : ''}

          <!-- SVG Visual Price Ladder Graph -->
          <div class="tlg-ladder-container" style="width:100%; overflow-x:auto; margin-bottom:14px; background:var(--bg-surface, #0c1220); border-radius:8px;">
            ${svgChartHtml}
          </div>

          <!-- Lightweight Charts Candlestick Container (Initially Hidden) -->
          <div class="tlg-chart-container" style="display:none; width:100%; height:340px; margin-bottom:14px; background:var(--bg-surface, #0c1220); border-radius:8px; position:relative; overflow:hidden;"></div>

          <!-- Dark Pool On-Demand Container (Initially Hidden) -->
          <div class="tlg-darkpool-container" style="display:none; width:100%; margin-bottom:14px; background:#090d16; border:1px solid rgba(148, 163, 184, 0.18); border-radius:8px; padding:14px; box-sizing:border-box;"></div>


          <!-- P&L Scenario Summary Cards -->
          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:10px; margin-bottom:14px;">
            
            <!-- Max Risk at Stop -->
            <div style="background:rgba(244, 63, 94, 0.08); border:1px solid rgba(244, 63, 94, 0.3); border-radius:6px; padding:10px 12px;">
              <div style="font-size:10px; font-weight:800; color:var(--rose, #f43f5e); text-transform:uppercase;">MAX RISK (AT STOP)</div>
              <div class="tlg-loss-val" style="font-family:'JetBrains Mono',monospace; font-size:16px; font-weight:900; color:var(--rose, #f43f5e); margin-top:2px;">
                ${plan.noEntry ? '—' : `-$${maxLossDollars.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
              </div>
              <div style="font-size:10.5px; color:var(--text-muted); margin-top:2px;">
                ${plan.noEntry ? 'no new entry — levels for reference' : `-${plan.riskPct.toFixed(1)}% at ${plan.stop ? '$' + plan.stop.toFixed(2) : '--'} (-1.00R)`}
              </div>
            </div>

            <!-- Gain at Target 1 -->
            <div style="background:rgba(16, 185, 129, 0.08); border:1px solid rgba(16, 185, 129, 0.3); border-radius:6px; padding:10px 12px;">
              <div style="font-size:10px; font-weight:800; color:var(--emerald, #10b981); text-transform:uppercase;">PROFIT AT TARGET 1</div>
              <div class="tlg-t1-val" style="font-family:'JetBrains Mono',monospace; font-size:16px; font-weight:900; color:var(--emerald, #10b981); margin-top:2px;">
                ${(plan.noEntry || !plan.t1) ? '—' : `+$${t1GainDollars.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
              </div>
              <div style="font-size:10.5px; color:var(--text-muted); margin-top:2px;">
                ${!plan.t1 ? 'not set' : (plan.noEntry ? `level $${plan.t1.toFixed(2)}` : `+${plan.reward1Pct.toFixed(1)}% at $${plan.t1.toFixed(2)} (${plan.rr1 ? '+' + plan.rr1.toFixed(2) + 'R' : '--'})`)}
              </div>
            </div>

            <!-- Gain at Target 2 -->
            <div style="background:rgba(16, 185, 129, 0.12); border:1px solid rgba(16, 185, 129, 0.4); border-radius:6px; padding:10px 12px;">
              <div style="font-size:10px; font-weight:800; color:#34d399; text-transform:uppercase;">PROFIT AT TARGET 2</div>
              <div class="tlg-t2-val" style="font-family:'JetBrains Mono',monospace; font-size:16px; font-weight:900; color:#34d399; margin-top:2px;">
                ${(plan.noEntry || !plan.t2) ? '—' : `+$${t2GainDollars.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
              </div>
              <div style="font-size:10.5px; color:var(--text-muted); margin-top:2px;">
                ${!plan.t2 ? 'not set' : (plan.noEntry ? `level $${plan.t2.toFixed(2)}` : `+${plan.reward2Pct.toFixed(1)}% at $${plan.t2.toFixed(2)} (${plan.rr2 ? '+' + plan.rr2.toFixed(1) + 'R' : '--'})`)}
              </div>
            </div>

            <!-- Reward-to-Risk Ratio -->
            <div style="background:var(--bg-subtle, #131d31); border:1px solid var(--border, #334866); border-radius:6px; padding:10px 12px;">
              <div style="font-size:10px; font-weight:800; color:var(--cyan, #06b6d4); text-transform:uppercase;">REWARD-TO-RISK</div>
              <div style="font-family:'JetBrains Mono',monospace; font-size:16px; font-weight:900; color:var(--text-main); margin-top:2px;">
                ${plan.noEntry ? '—' : `1 : ${plan.rr1 ? plan.rr1.toFixed(2) : '--'}`}
              </div>
              <div style="font-size:10.5px; color:${plan.noEntry ? 'var(--text-muted)' : ((plan.rr1 && plan.rr1 >= 2.0 - 1e-6) ? 'var(--emerald)' : 'var(--amber)')}; font-weight:700; margin-top:2px;">
                ${plan.noEntry ? '🛡️ Manage Position (No New Entry)' : ((plan.rr1 && plan.rr1 >= 2.0 - 1e-6) ? '✅ Institutional Pass (≥ 2.0R)' : '⚠️ Sub-2.0R Geometry')}
              </div>
            </div>

          </div>

          <!-- Institutional Directives Strip -->
          <div style="background:var(--bg-subtle, #131d31); border:1px solid var(--border, #334866); border-radius:6px; padding:12px 14px; font-size:11.5px; line-height:1.5;">
            <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(280px, 1fr)); gap:10px;">
              <div>
                <span style="font-weight:800; color:var(--cyan, #06b6d4);">🎯 Equity (Shares):</span>
                <span style="color:var(--text-main);">${plan.noEntry ? 'No new entry — manage the existing position.' : (plan.levelGateRejected ? `Gate rejected — do NOT place order ($${plan.entryPrice.toFixed(2)} reference only).` : `Resting GTC Limit @ $${plan.entryPrice.toFixed(2)}.`)} Tactical Stop: Daily close ${plan.isLong ? 'below' : 'above'} ${plan.stop ? '$' + plan.stop.toFixed(2) : '--'}. Target 1: ${plan.t1 ? '$' + plan.t1.toFixed(2) : '--'}. Target 2: ${plan.t2 ? '$' + plan.t2.toFixed(2) : '--'}.</span>
              </div>
              <div>
                <span style="font-weight:800; color:var(--amber, #f59e0b);">⚖️ Allocation:</span>
                <span style="color:var(--text-main);">${plan.allocation}</span>
              </div>
              <div style="grid-column: 1 / -1;">
                <span style="font-weight:800; color:var(--emerald, #10b981);">🛡️ Options Directives:</span>
                <span style="color:var(--text-muted);">${plan.optionsDirective}</span>
              </div>
              <div style="grid-column: 1 / -1; border-top:1px dashed var(--border); padding-top:6px; margin-top:2px;">
                <span style="font-weight:800; color:var(--rose, #f43f5e);">🛑 The ONE Thing Invalidation:</span>
                <span style="color:var(--text-main); font-weight:600;">${plan.invalidationRule}</span>
              </div>
            </div>
          </div>

        </div>
      `;
    },

    // -------------------------------------------------------------------------
    // 4. TRADINGVIEW LIGHTWEIGHT CHARTS BUILDER
    // -------------------------------------------------------------------------
    renderLightweightChart(chartEl, plan) {
      if (!chartEl) return;
      if (!window.LightweightCharts) {
        chartEl.innerHTML = `
          <div style="height:100%; display:flex; align-items:center; justify-content:center; color:var(--text-muted); flex-direction:column; gap:8px;">
            <span style="font-size:24px;">📈</span>
            <div style="font-weight:700;">Lightweight Charts library initializing...</div>
          </div>
        `;
        return;
      }

      chartEl.innerHTML = '';
      const isDark = document.documentElement.getAttribute('data-theme') !== 'light';

      const chart = window.LightweightCharts.createChart(chartEl, {
        width: chartEl.clientWidth || 880,
        height: 340,
        layout: {
          background: { type: 'solid', color: isDark ? '#0c1220' : '#ffffff' },
          textColor: isDark ? '#94a3b8' : '#334155',
        },
        grid: {
          vertLines: { color: isDark ? 'rgba(51, 72, 102, 0.25)' : 'rgba(226, 232, 240, 0.6)' },
          horzLines: { color: isDark ? 'rgba(51, 72, 102, 0.25)' : 'rgba(226, 232, 240, 0.6)' },
        },
        crosshair: {
          mode: window.LightweightCharts.CrosshairMode ? window.LightweightCharts.CrosshairMode.Normal : 1,
        },
        rightPriceScale: {
          borderColor: isDark ? '#334866' : '#cbd5e1',
        },
        timeScale: {
          borderColor: isDark ? '#334866' : '#cbd5e1',
          timeVisible: true,
          secondsVisible: false,
        },
      });

      const candleSeries = chart.addCandlestickSeries({
        upColor: '#10b981',
        downColor: '#f43f5e',
        borderDownColor: '#f43f5e',
        borderUpColor: '#10b981',
        wickDownColor: '#f43f5e',
        wickUpColor: '#10b981',
      });

      // Target 2 Price Line
      if (plan.t2) {
        candleSeries.createPriceLine({
          price: plan.t2,
          color: '#34d399',
          lineWidth: 2,
          lineStyle: window.LightweightCharts.LineStyle ? window.LightweightCharts.LineStyle.Dashed : 2,
          axisLabelVisible: true,
          title: `T2 $${plan.t2.toFixed(2)} (+${plan.rr2 ? plan.rr2.toFixed(1) + 'R' : ''})`,
        });
      }

      // Target 1 Price Line
      if (plan.t1) {
        candleSeries.createPriceLine({
          price: plan.t1,
          color: '#10b981',
          lineWidth: 2,
          lineStyle: window.LightweightCharts.LineStyle ? window.LightweightCharts.LineStyle.Solid : 0,
          axisLabelVisible: true,
          title: `T1 $${plan.t1.toFixed(2)} (+${plan.rr1 ? plan.rr1.toFixed(2) + 'R' : ''})`,
        });
      }

      // Limit Entry Price Line
      if (plan.entryPrice) {
        candleSeries.createPriceLine({
          price: plan.entryPrice,
          color: '#06b6d4',
          lineWidth: 2,
          lineStyle: window.LightweightCharts.LineStyle ? window.LightweightCharts.LineStyle.Solid : 0,
          axisLabelVisible: true,
          title: `LIMIT $${plan.entryPrice.toFixed(2)}`,
        });
      }

      // Tactical Stop Price Line
      if (plan.stop) {
        candleSeries.createPriceLine({
          price: plan.stop,
          color: '#f43f5e',
          lineWidth: 2,
          lineStyle: window.LightweightCharts.LineStyle ? window.LightweightCharts.LineStyle.Solid : 0,
          axisLabelVisible: true,
          title: `STOP $${plan.stop.toFixed(2)} (-1.0R)`,
        });
      }

      // Live Spot Marker Line
      if (plan.livePrice) {
        candleSeries.createPriceLine({
          price: plan.livePrice,
          color: '#f59e0b',
          lineWidth: 2,
          lineStyle: window.LightweightCharts.LineStyle ? window.LightweightCharts.LineStyle.Dotted : 1,
          axisLabelVisible: true,
          title: `LIVE $${plan.livePrice.toFixed(2)}`,
        });
      }

      // Real daily bars from the candle endpoint — never synthetic.
      fetch(`/api/research/${encodeURIComponent(plan.ticker)}/candles?limit=120`)
        .then(r => (r.ok ? r.json() : Promise.reject(new Error(`candles ${r.status}`))))
        .then(d => {
          const seen = new Set();
          const bars = (d.candles || [])
            .filter(b => b && b.time && b.close && !seen.has(b.time) && seen.add(b.time))
            .sort((a, b) => (a.time < b.time ? -1 : 1))
            .map(b => ({ time: b.time, open: +b.open, high: +b.high, low: +b.low, close: +b.close }));
          if (!bars.length) throw new Error('no candles');
          // Live price is drawn by the LIVE price line above — never written into a real bar.
          candleSeries.setData(bars);
          chart.timeScale().fitContent();
        })
        .catch(() => {
          chartEl.innerHTML = `<div style="height:100%; display:flex; align-items:center; justify-content:center; color:var(--text-muted); font-weight:600;">No price history available for ${plan.ticker}.</div>`;
        });

      chartEl._lwChart = chart;
    },

    // -------------------------------------------------------------------------
    // 4B. FULL INTERACTIVE TRADINGVIEW CHART WITH OHLCV, MAs & LEVELS
    // -------------------------------------------------------------------------
    renderFullInteractiveChart(containerEl, data, options = {}) {
      if (!containerEl) return;
      if (!window.LightweightCharts) {
        containerEl.innerHTML = `
          <div style="height:100%; min-height:480px; display:flex; align-items:center; justify-content:center; color:var(--text-muted); flex-direction:column; gap:12px;">
            <span style="font-size:32px;">📈</span>
            <div style="font-weight:700; font-size:14px; color:var(--text-main);">Loading TradingView Lightweight Chart Engine...</div>
          </div>
        `;
        return;
      }

      const sym = (data.ticker || options.ticker || 'STOCK').toUpperCase();
      const plan = this.parsePlan(data) || {};
      const isDark = document.documentElement.getAttribute('data-theme') !== 'light';

      // Clean existing chart instance and observers if present
      if (containerEl._chartInstance) {
        try { containerEl._chartInstance.remove(); } catch (e) {}
        containerEl._chartInstance = null;
      }
      if (containerEl._resizeObserver) {
        try { containerEl._resizeObserver.disconnect(); } catch (e) {}
        containerEl._resizeObserver = null;
      }

      containerEl.innerHTML = `
        <div class="tv-interactive-wrapper" style="height:100%; display:flex; flex-direction:column; min-height:580px; background:var(--bg-surface, #0f172a); border-radius:8px; overflow:hidden;">
          <!-- Chart Header Toolbar -->
          <div class="tv-interactive-toolbar" style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; padding:8px 14px; background:var(--bg-subtle, #1e293b); border-bottom:1px solid var(--border, #334155); flex-shrink:0;">
            <div style="display:flex; align-items:center; gap:10px;">
              <span style="font-weight:800; font-size:14px; color:var(--text-main, #f8fafc); font-family:'Outfit',sans-serif;">📈 $${sym}</span>
              <span id="tv-chart-spot-pill" class="pill green" style="font-size:10px; padding:2px 7px; font-family:'JetBrains Mono',monospace;">
                <span class="dot pulse"></span><span id="tv-chart-spot-val">${plan.livePrice ? '$' + plan.livePrice.toFixed(2) : (plan.spotPrice ? '$' + plan.spotPrice.toFixed(2) : 'Daily Stream')}</span>
              </span>
            </div>

            <!-- Timeframe Ranges -->
            <div style="display:flex; align-items:center; gap:4px;" id="tv-chart-ranges">
              <span style="font-size:10px; color:var(--text-muted); font-weight:700; margin-right:2px; text-transform:uppercase;">Range:</span>
              <button class="btn secondary tv-range-btn" data-bars="21" style="padding:2px 7px; font-size:10.5px; font-weight:700;">1M</button>
              <button class="btn secondary tv-range-btn" data-bars="63" style="padding:2px 7px; font-size:10.5px; font-weight:700;">3M</button>
              <button class="btn secondary tv-range-btn active" data-bars="126" style="padding:2px 7px; font-size:10.5px; font-weight:700; background:var(--cyan, #06b6d4); color:#000;">6M</button>
              <button class="btn secondary tv-range-btn" data-bars="252" style="padding:2px 7px; font-size:10.5px; font-weight:700;">1Y</button>
              <button class="btn secondary tv-range-btn" data-bars="9999" style="padding:2px 7px; font-size:10.5px; font-weight:700;">ALL</button>
            </div>

            <!-- Indicators & Direct TV Link -->
            <div style="display:flex; align-items:center; gap:5px; flex-wrap:wrap;">
              <button class="btn secondary tv-ind-btn active" id="tv-btn-ema20" style="padding:2px 7px; font-size:10px; font-weight:700; color:#06b6d4; border-color:#06b6d4;" title="Toggle 20 EMA">EMA 20</button>
              <button class="btn secondary tv-ind-btn active" id="tv-btn-sma50" style="padding:2px 7px; font-size:10px; font-weight:700; color:#f59e0b; border-color:#f59e0b;" title="Toggle 50 SMA">SMA 50</button>
              <button class="btn secondary tv-ind-btn active" id="tv-btn-sma200" style="padding:2px 7px; font-size:10px; font-weight:700; color:#a78bfa; border-color:#a78bfa;" title="Toggle 200 SMA">SMA 200</button>
              <button class="btn secondary tv-ind-btn active" id="tv-btn-levels" style="padding:2px 7px; font-size:10px; font-weight:700; color:#10b981; border-color:#10b981;" title="Toggle Deep Research Trade Levels">Levels</button>
              <button class="btn secondary" id="tv-btn-fit" style="padding:2px 8px; font-size:10.5px; font-weight:700;" title="Fit chart view">⛶ Fit</button>
              <a href="https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=D" target="_blank" class="btn secondary" style="padding:2px 10px; font-size:11px; font-weight:800; color:var(--blue, #38bdf8); text-decoration:none; margin-left:4px; display:inline-flex; align-items:center; gap:4px; border-color:var(--blue, #38bdf8);" title="Open your logged-in TradingView session with the Rev - Enhanced v2 layout (Pine indicators, drawing tools & cloud alerts)">
                🚀 Personal Layout (jPAQSlZC) ↗
              </a>
            </div>
          </div>

          <!-- Chart Body -->
          <div id="tv-interactive-canvas-wrap" style="flex:1; width:100%; min-height:520px; position:relative;">
            <div id="tv-chart-loading" style="position:absolute; inset:0; display:flex; align-items:center; justify-content:center; color:var(--text-muted); background:var(--bg-surface); z-index:3; font-size:12px; font-weight:600; gap:8px;">
              <span class="dot pulse" style="background:#06b6d4;"></span>
              <span>Fetching real OHLCV candle history for $${sym}...</span>
            </div>
          </div>
        </div>
      `;

      const canvasWrap = containerEl.querySelector('#tv-interactive-canvas-wrap');
      const loadingEl = containerEl.querySelector('#tv-chart-loading');

      const chart = window.LightweightCharts.createChart(canvasWrap, {
        width: canvasWrap.clientWidth || 900,
        height: canvasWrap.clientHeight || 540,
        layout: {
          background: { type: 'solid', color: isDark ? '#0c1220' : '#ffffff' },
          textColor: isDark ? '#94a3b8' : '#334155',
        },
        grid: {
          vertLines: { color: isDark ? 'rgba(51, 72, 102, 0.22)' : 'rgba(226, 232, 240, 0.6)' },
          horzLines: { color: isDark ? 'rgba(51, 72, 102, 0.22)' : 'rgba(226, 232, 240, 0.6)' },
        },
        crosshair: {
          mode: window.LightweightCharts.CrosshairMode ? window.LightweightCharts.CrosshairMode.Normal : 1,
        },
        rightPriceScale: {
          borderColor: isDark ? '#334866' : '#cbd5e1',
          scaleMargins: { top: 0.1, bottom: 0.2 },
        },
        timeScale: {
          borderColor: isDark ? '#334866' : '#cbd5e1',
          timeVisible: true,
          secondsVisible: false,
        },
      });

      containerEl._chartInstance = chart;

      // Candlestick Series
      const candleSeries = chart.addCandlestickSeries({
        upColor: '#10b981',
        downColor: '#f43f5e',
        borderDownColor: '#f43f5e',
        borderUpColor: '#10b981',
        wickDownColor: '#f43f5e',
        wickUpColor: '#10b981',
      });

      // Volume Series (overlay on bottom 20% of pane)
      const volumeSeries = chart.addHistogramSeries({
        priceFormat: { type: 'volume' },
        priceScaleId: '',
        scaleMargins: { top: 0.8, bottom: 0 },
      });

      // Moving Average Line Series
      const ema20Series = chart.addLineSeries({ color: '#06b6d4', lineWidth: 1.5, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
      const sma50Series = chart.addLineSeries({ color: '#f59e0b', lineWidth: 1.5, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
      const sma200Series = chart.addLineSeries({ color: '#a78bfa', lineWidth: 1.5, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });

      // ResizeObserver
      if (window.ResizeObserver) {
        const ro = new ResizeObserver(entries => {
          for (const entry of entries) {
            if (entry.contentRect.width > 0 && entry.contentRect.height > 0) {
              try {
                chart.applyOptions({
                  width: entry.contentRect.width,
                  height: entry.contentRect.height,
                });
              } catch (e) {}
            }
          }
        });
        ro.observe(canvasWrap);
        containerEl._resizeObserver = ro;
      }

      // Fetch Real Candles
      fetch(`/api/research/${encodeURIComponent(sym)}/candles?limit=260`)
        .then(r => r.ok ? r.json() : Promise.reject(new Error(`Candle HTTP ${r.status}`)))
        .then(res => {
          if (loadingEl) loadingEl.style.display = 'none';
          const raw = res.candles || [];
          const seen = new Set();
          const bars = raw
            .filter(b => b && b.time && b.close && !seen.has(b.time) && seen.add(b.time))
            .sort((a, b) => (a.time < b.time ? -1 : 1))
            .map(b => ({
              time: b.time,
              open: +b.open,
              high: +b.high,
              low: +b.low,
              close: +b.close,
              volume: +b.volume || 0,
            }));

          if (!bars.length) {
            if (loadingEl) {
              loadingEl.style.display = 'flex';
              loadingEl.innerText = `No price history available for ${sym}.`;
            }
            return;
          }

          candleSeries.setData(bars.map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close })));

          // Volume Data
          const volData = bars.map(b => ({
            time: b.time,
            value: b.volume,
            color: b.close >= b.open ? 'rgba(16, 185, 129, 0.4)' : 'rgba(244, 63, 94, 0.4)',
          }));
          volumeSeries.setData(volData);

          // Calculate Moving Averages over full candle array
          const closes = bars.map(b => b.close);

          // EMA 20
          const ema20Data = [];
          const k20 = 2 / 21;
          let ema20 = null;
          for (let i = 0; i < bars.length; i++) {
            if (ema20 === null) {
              if (i >= 19) {
                let s = 0;
                for (let j = 0; j <= i; j++) s += closes[j];
                ema20 = s / (i + 1);
                ema20Data.push({ time: bars[i].time, value: ema20 });
              }
            } else {
              ema20 = closes[i] * k20 + ema20 * (1 - k20);
              ema20Data.push({ time: bars[i].time, value: ema20 });
            }
          }
          ema20Series.setData(ema20Data);

          // SMA 50
          const sma50Data = [];
          let sum50 = 0;
          for (let i = 0; i < bars.length; i++) {
            sum50 += closes[i];
            if (i >= 50) sum50 -= closes[i - 50];
            if (i >= 49) {
              sma50Data.push({ time: bars[i].time, value: sum50 / 50 });
            }
          }
          sma50Series.setData(sma50Data);

          // SMA 200
          const sma200Data = [];
          let sum200 = 0;
          for (let i = 0; i < bars.length; i++) {
            sum200 += closes[i];
            if (i >= 200) sum200 -= closes[i - 200];
            if (i >= 199) {
              sma200Data.push({ time: bars[i].time, value: sum200 / 200 });
            }
          }
          sma200Series.setData(sma200Data);

          // Add Trade Level Lines
          const priceLines = [];
          const LS = window.LightweightCharts.LineStyle || { Solid: 0, Dotted: 1, Dashed: 2 };

          if (plan.t2) {
            priceLines.push(candleSeries.createPriceLine({
              price: plan.t2,
              color: '#34d399',
              lineWidth: 2,
              lineStyle: LS.Dashed,
              axisLabelVisible: true,
              title: `T2 $${plan.t2.toFixed(2)} (+${plan.rr2 ? plan.rr2.toFixed(1) + 'R' : ''})`,
            }));
          }
          if (plan.t1) {
            priceLines.push(candleSeries.createPriceLine({
              price: plan.t1,
              color: '#10b981',
              lineWidth: 2,
              lineStyle: LS.Solid,
              axisLabelVisible: true,
              title: `T1 $${plan.t1.toFixed(2)} (+${plan.rr1 ? plan.rr1.toFixed(2) + 'R' : ''})`,
            }));
          }
          if (plan.entryPrice) {
            priceLines.push(candleSeries.createPriceLine({
              price: plan.entryPrice,
              color: '#06b6d4',
              lineWidth: 2,
              lineStyle: LS.Solid,
              axisLabelVisible: true,
              title: `LIMIT $${plan.entryPrice.toFixed(2)}`,
            }));
          }
          if (plan.breakout && Math.abs(plan.breakout - (plan.entryPrice || 0)) > 0.05) {
            priceLines.push(candleSeries.createPriceLine({
              price: plan.breakout,
              color: '#fbbf24',
              lineWidth: 1.5,
              lineStyle: LS.Dashed,
              axisLabelVisible: true,
              title: `TRIGGER $${plan.breakout.toFixed(2)}`,
            }));
          }
          if (plan.stop) {
            priceLines.push(candleSeries.createPriceLine({
              price: plan.stop,
              color: '#f43f5e',
              lineWidth: 2,
              lineStyle: LS.Solid,
              axisLabelVisible: true,
              title: `STOP $${plan.stop.toFixed(2)} (-1.0R)`,
            }));
          }
          const spotVal = plan.livePrice || plan.spotPrice || (bars.length ? bars[bars.length - 1].close : null);
          if (spotVal) {
            priceLines.push(candleSeries.createPriceLine({
              price: spotVal,
              color: '#f59e0b',
              lineWidth: 1.5,
              lineStyle: LS.Dotted,
              axisLabelVisible: true,
              title: `LIVE $${spotVal.toFixed(2)}`,
            }));
          }

          // Initial 6M Zoom View (126 bars)
          const initialBars = Math.min(126, bars.length);
          chart.timeScale().setVisibleLogicalRange({
            from: bars.length - initialBars,
            to: bars.length - 1,
          });

          // Wire Range Buttons
          const rangeBtns = containerEl.querySelectorAll('.tv-range-btn');
          rangeBtns.forEach(btn => {
            btn.addEventListener('click', () => {
              rangeBtns.forEach(b => {
                b.classList.remove('active');
                b.style.background = '';
                b.style.color = '';
              });
              btn.classList.add('active');
              btn.style.background = 'var(--cyan, #06b6d4)';
              btn.style.color = '#000';
              const n = parseInt(btn.dataset.bars, 10) || 126;
              if (n >= bars.length) {
                chart.timeScale().fitContent();
              } else {
                chart.timeScale().setVisibleLogicalRange({
                  from: bars.length - n,
                  to: bars.length - 1,
                });
              }
            });
          });

          // Wire Indicator Buttons
          const emaBtn = containerEl.querySelector('#tv-btn-ema20');
          let emaVisible = true;
          if (emaBtn) {
            emaBtn.addEventListener('click', () => {
              emaVisible = !emaVisible;
              ema20Series.applyOptions({ visible: emaVisible });
              emaBtn.classList.toggle('active', emaVisible);
              emaBtn.style.opacity = emaVisible ? '1' : '0.45';
            });
          }

          const sma50Btn = containerEl.querySelector('#tv-btn-sma50');
          let sma50Visible = true;
          if (sma50Btn) {
            sma50Btn.addEventListener('click', () => {
              sma50Visible = !sma50Visible;
              sma50Series.applyOptions({ visible: sma50Visible });
              sma50Btn.classList.toggle('active', sma50Visible);
              sma50Btn.style.opacity = sma50Visible ? '1' : '0.45';
            });
          }

          const sma200Btn = containerEl.querySelector('#tv-btn-sma200');
          let sma200Visible = true;
          if (sma200Btn) {
            sma200Btn.addEventListener('click', () => {
              sma200Visible = !sma200Visible;
              sma200Series.applyOptions({ visible: sma200Visible });
              sma200Btn.classList.toggle('active', sma200Visible);
              sma200Btn.style.opacity = sma200Visible ? '1' : '0.45';
            });
          }

          const levelsBtn = containerEl.querySelector('#tv-btn-levels');
          let levelsVisible = true;
          if (levelsBtn) {
            levelsBtn.addEventListener('click', () => {
              levelsVisible = !levelsVisible;
              priceLines.forEach(pl => {
                try {
                  if (levelsVisible) {
                    candleSeries.createPriceLine(pl.options());
                  } else {
                    candleSeries.removePriceLine(pl);
                  }
                } catch (e) {}
              });
              levelsBtn.classList.toggle('active', levelsVisible);
              levelsBtn.style.opacity = levelsVisible ? '1' : '0.45';
            });
          }

          const fitBtn = containerEl.querySelector('#tv-btn-fit');
          if (fitBtn) {
            fitBtn.addEventListener('click', () => {
              chart.timeScale().fitContent();
            });
          }
        })
        .catch(err => {
          if (loadingEl) {
            loadingEl.style.display = 'flex';
            loadingEl.innerHTML = `
              <div style="text-align:center; color:#f43f5e;">
                <div style="font-weight:700;">Could not load candles for $${sym}</div>
                <div style="font-size:11px; margin-top:4px; color:var(--text-muted);">${err.message}</div>
                <a href="https://www.tradingview.com/chart/jPAQSlZC/?symbol=${encodeURIComponent(sym)}&interval=D" target="_blank" class="btn secondary" style="margin-top:10px; display:inline-block; font-size:11px; font-weight:700; color:var(--blue);">🚀 Open TradingView Layout (jPAQSlZC) ↗</a>
              </div>
            `;
          }
        });
    },

    // -------------------------------------------------------------------------
    // 5. INTERACTIVE SIZING & P&L WIREUP
    // -------------------------------------------------------------------------
    attachHandlers(container) {
      if (!container) return;
      const card = container.querySelector('.trade-level-visualizer-card') || container;
      if (!card || !card.dataset) return;

      const entry = parseFloat(card.dataset.entry);
      const stop = parseFloat(card.dataset.stop);
      const t1 = parseFloat(card.dataset.t1);
      const t2 = parseFloat(card.dataset.t2);
      const side = card.dataset.side || 'LONG';
      const noEntry = card.dataset.noEntry === '1';

      // Sizing Buttons (only active when an entry & stop exist)
      if (entry > 0 && stop > 0 && !noEntry) {
        const riskPerShare = Math.abs(entry - stop);
        const reward1PerShare = t1 ? Math.abs(t1 - entry) : 0;
        const reward2PerShare = t2 ? Math.abs(t2 - entry) : 0;
        const sizeBtns = card.querySelectorAll('.tlg-size-btn');
        const lossValEl = card.querySelector('.tlg-loss-val');
        const t1ValEl = card.querySelector('.tlg-t1-val');
        const t2ValEl = card.querySelector('.tlg-t2-val');

        sizeBtns.forEach(btn => {
          btn.addEventListener('click', () => {
            sizeBtns.forEach(b => {
              b.style.background = 'transparent';
              b.style.color = 'var(--text-main)';
              b.style.fontWeight = '700';
            });
            btn.style.background = 'var(--cyan, #06b6d4)';
            btn.style.color = '#fff';
            btn.style.fontWeight = '800';

            const shares = parseInt(btn.dataset.shares, 10) || 100;

            if (lossValEl) {
              const loss = riskPerShare * shares;
              lossValEl.innerText = `-$${loss.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
            }
            if (t1ValEl && t1 > 0) {
              const gain1 = reward1PerShare * shares;
              t1ValEl.innerText = `+$${gain1.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
            }
            if (t2ValEl && t2 > 0) {
              const gain2 = reward2PerShare * shares;
              t2ValEl.innerText = `+$${gain2.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
            }
          });
        });
      }

      // View Mode Toggle (Ladder vs Lightweight Chart vs Dark Pool) — always wired, including MANAGE / NO_ENTRY
      const modeBtns = card.querySelectorAll('.tlg-mode-btn');
      const ladderView = card.querySelector('.tlg-ladder-container');
      const chartView = card.querySelector('.tlg-chart-container');
      const dpView = card.querySelector('.tlg-darkpool-container');

      modeBtns.forEach(btn => {
        btn.addEventListener('click', () => {
          modeBtns.forEach(b => {
            b.style.background = 'transparent';
            b.style.color = 'var(--text-main)';
            b.style.fontWeight = '700';
          });
          btn.style.background = 'var(--cyan, #06b6d4)';
          btn.style.color = '#fff';
          btn.style.fontWeight = '800';

          const mode = btn.dataset.mode;
          if (mode === 'chart') {
            if (ladderView) ladderView.style.display = 'none';
            if (dpView) dpView.style.display = 'none';
            if (chartView) {
              chartView.style.display = 'block';
              if (!chartView._lwChart) {
                const plan = TradeLevelGraph.parsePlan({
                  ticker: card.dataset.ticker,
                  live_price: parseFloat(card.dataset.live || entry || 0),
                  watch_levels: {
                    side,
                    kind: noEntry ? 'MANAGE' : 'NEW',
                    shares_plan: {
                      side,
                      entry_type: noEntry ? 'NO_ENTRY' : 'LIMIT',
                      entry_zone_low: noEntry ? 0 : entry,
                      entry_zone_high: noEntry ? 0 : entry,
                      tactical_stop: stop,
                      target_1: t1,
                      target_2: t2,
                    }
                  }
                });
                TradeLevelGraph.renderLightweightChart(chartView, plan);
              }
            }
          } else if (mode === 'darkpool') {
            if (ladderView) ladderView.style.display = 'none';
            if (chartView) chartView.style.display = 'none';
            if (dpView) {
              dpView.style.display = 'block';
              TradeLevelGraph.renderDarkPoolView(dpView, card.dataset.ticker);
            }
          } else {
            if (chartView) chartView.style.display = 'none';
            if (dpView) dpView.style.display = 'none';
            if (ladderView) ladderView.style.display = 'block';
          }
        });
      });
    },

    // -------------------------------------------------------------------------
    // 6. ON-DEMAND DARK POOL LEVEL LADDER
    // -------------------------------------------------------------------------
    renderDarkPoolView(container, ticker, forceRefresh = false) {
      if (!container || !ticker) return;
      if (container._loadedTicker === ticker && !forceRefresh) return;

      container.innerHTML = `
        <div style="padding:28px 16px; text-align:center; color:var(--text-muted); font-family:var(--font-mono);">
          <div style="font-size:24px; margin-bottom:8px;">🟣</div>
          <div style="font-size:12px; font-weight:700; color:var(--text-main);">Querying On-Demand Dark Pool Tape for $${ticker}...</div>
          <div style="font-size:10.5px; margin-top:4px; color:#64748b;">Filtering off-exchange TRF prints via Alpaca SIP</div>
        </div>
      `;

      fetch(`/api/darkpool/${encodeURIComponent(ticker)}${forceRefresh ? '?force=true' : ''}`)
        .then(r => r.json())
        .then(dp => {
          if (dp.status !== 'ok') {
            container.innerHTML = `<div style="padding:20px; text-align:center; color:#f43f5e; font-size:12px;">Dark Pool unavailable: ${dp.message || 'Error'}</div>`;
            return;
          }
          container._loadedTicker = ticker;
          const ladder = dp.ladder || [];
          const shelves = dp.major_shelves || [];
          const sigs = dp.signature_prints || [];
          const buyPct = Number(dp.dp_buy_pct || 50).toFixed(1);
          const sent = dp.sentiment || 'BALANCED';
          const sentCol = (sent.includes('BULLISH') || sent.includes('ACCUMULATION')) ? '#10b981' : ((sent.includes('BEARISH') || sent.includes('DISTRIBUTION')) ? '#f43f5e' : '#38bdf8');

          container.innerHTML = `
            <div style="display:flex; flex-direction:column; gap:12px; font-family:var(--font-mono);">
              <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                <div style="display:flex; align-items:center; gap:8px;">
                  <span style="font-weight:800; font-size:13px; color:#f8fafc;">🟣 OFF-EXCHANGE ORDER FLOW</span>
                  <span style="font-size:10px; padding:2px 7px; border-radius:4px; background:rgba(168,85,247,0.2); color:#c084fc; font-weight:700;">${Number(dp.dp_total_volume || 0).toLocaleString()} shs ($${Number(dp.dp_total_notional || 0).toLocaleString(undefined, {maximumFractionDigits:0})})</span>
                  <span style="font-size:10.5px; font-weight:800; color:${sentCol};">${sent} (${buyPct}%)</span>
                </div>
                <button type="button" class="btn-refresh-dp" style="padding:2px 8px; font-size:10px; font-weight:700; border-radius:4px; border:1px solid #334866; background:#131d31; color:#94a3b8; cursor:pointer;">🔄 Refresh</button>
              </div>

              <!-- Price Ladder Table -->
              <div style="max-height:300px; overflow-y:auto; scrollbar-width:thin;">
                <table style="width:100%; border-collapse:separate; border-spacing:0 2px; font-size:11px;">
                  <thead>
                    <tr style="color:#64748b; font-size:10px; text-transform:uppercase; text-align:left;">
                      <th style="padding:4px 8px; width:75px;">Price</th>
                      <th style="padding:4px 8px; width:50px; text-align:center;">Prints</th>
                      <th style="padding:4px 8px;">Volume Share</th>
                      <th style="padding:4px 8px; width:95px; text-align:right;">Notional</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${ladder.slice(0, 40).map(row => `
                      <tr style="background:${row.is_major_shelf ? 'rgba(147, 51, 234, 0.16)' : 'rgba(18, 25, 41, 0.6)'};">
                        <td style="padding:4px 8px; font-weight:800; color:#f8fafc;">${row.is_major_shelf ? '⭐ ' : ''}$${Number(row.price).toFixed(2)}</td>
                        <td style="padding:4px 8px; text-align:center; color:#94a3b8;">${row.prints}</td>
                        <td style="padding:4px 8px; position:relative;">
                          <div style="position:absolute; top:2px; bottom:2px; left:0; width:${Math.max(row.pct_of_max, 2)}%; background:${row.is_major_shelf ? 'linear-gradient(90deg, rgba(168,85,247,0.9), rgba(192,132,252,0.4))' : 'linear-gradient(90deg, rgba(147,51,234,0.6), rgba(168,85,247,0.25))'}; border-radius:3px;"></div>
                          <span style="position:relative; z-index:2; font-weight:800; color:#fff; text-shadow:0 1px 2px rgba(0,0,0,0.8);">${Number(row.volume).toLocaleString()}</span>
                        </td>
                        <td style="padding:4px 8px; text-align:right; color:#cbd5e1;">$${Number(row.notional).toLocaleString(undefined, {maximumFractionDigits:0})}</td>
                      </tr>
                    `).join('')}
                  </tbody>
                </table>
              </div>
            </div>
          `;

          const refBtn = container.querySelector('.btn-refresh-dp');
          if (refBtn) {
            refBtn.addEventListener('click', () => TradeLevelGraph.renderDarkPoolView(container, ticker, true));
          }
        })
        .catch(e => {
          container.innerHTML = `<div style="padding:20px; text-align:center; color:#f43f5e; font-size:12px;">Dark Pool fetch error: ${e}</div>`;
        });
    }
  };

  // Expose globally
  window.TradeLevelGraph = TradeLevelGraph;

})();
