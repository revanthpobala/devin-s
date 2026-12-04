"""
Trade Ideas Generator for Institutional Watchlist & Open Positions.
Generates structured, high-conviction informational trade ideas for:
1. Open Positions (Position Management, Profit Harvesting, Covered Calls, Stop Defense)
2. Stalking & In-Zone Candidates (Limit Execution, Options Spreads, R:R Math, Invalidation)
"""

from typing import Dict, List, Any, Optional


def generate_trade_ideas_for_target(target: Dict[str, Any], position: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    ideas = []
    sym = (target.get("ticker") or "").upper()
    spot = float(target.get("last_price") or target.get("spot_price") or 0.0)

    # Check if this target is an active position
    is_open = bool(position and (position.get("has_position") or position.get("quantity") or position.get("average_price") or position.get("qty"))) or (target.get("status") == "IN_TRADE") or bool(target.get("is_open_position"))

    if is_open:
        pos_data = position or target.get("position") or {}
        raw_qty = float(pos_data.get("quantity") if pos_data.get("quantity") is not None else (pos_data.get("qty") or 0.0))
        has_shares = raw_qty > 1e-6
        qty_f = raw_qty if has_shares else 1.0
        qty = max(1, int(round(qty_f)))
        has_leaps_hint = bool(int(pos_data.get("pmcc_lots") or 0) >= 1 or pos_data.get("pmcc_legs") or pos_data.get("options"))
        raw_entry = pos_data.get("average_price") or target.get("entry_price") or (spot if has_leaps_hint and not has_shares else None)
        if not raw_entry:
            return []
        try:
            entry = float(raw_entry)
            if entry <= 0:
                return []
        except (ValueError, TypeError):
            return []
        side = str(pos_data.get("side") or target.get("side") or "LONG").upper()
        stop = float(target.get("tactical_stop") or pos_data.get("stop") or 0.0)
        t1 = float(target.get("target_1") or pos_data.get("target") or 0.0)
        t2 = float(target.get("target_2") or 0.0)
        opt_plan = target.get("options_summary") or target.get("options_structure") or ""
        wt_pct = float(pos_data.get("portfolio_weight_pct") or 0.0)
        try:
            cc_entry = float(pos_data.get("cc_lot_avg_price") or entry)
            if cc_entry <= 0:
                cc_entry = entry
        except (ValueError, TypeError):
            cc_entry = entry
        is_core_cc = sym in ("GOOGL", "GOOG", "AMZN") or wt_pct >= 10.0 or (cc_entry > 0 and spot >= cc_entry * 1.60)
        pmcc_lots = int(pos_data.get("pmcc_lots") or 0)
        pmcc_legs = list(pos_data.get("pmcc_legs") or [])
        try:
            from src.tracking.position_targets import deliverable_cc_lots_for_position

            _li = deliverable_cc_lots_for_position(sym, pos_data)
            contracts_cc = int(_li["available_lots"])
            deliv_cc = int(_li["deliverable_lots"])
            pmcc_lots = int(_li.get("pmcc_lots") or pmcc_lots)
            pmcc_legs = list(_li.get("pmcc_legs") or pmcc_legs)
        except Exception:
            if "available_cc_lots" in pos_data:
                contracts_cc = int(pos_data.get("available_cc_lots") or 0)
                deliv_cc = int(pos_data.get("deliverable_cc_lots") or contracts_cc)
            elif pos_data.get("accounts"):
                deliv_cc = sum(int(float(a.get("quantity") if a.get("quantity") is not None else (a.get("shares") or 0)) // 100) for a in pos_data["accounts"])
                contracts_cc = deliv_cc
            else:
                deliv_cc = int(qty_f // 100)
                contracts_cc = deliv_cc
        cc_accts_str = ", ".join(
            f"{a.get('account')}"
            for a in (pos_data.get("accounts") or [])
            if float(a.get("quantity") if a.get("quantity") is not None else (a.get("shares") or 0)) >= 100
        )

        # 1. Scale-Out & Profit Taking Idea (only when shares are held and target is profitable vs basis;
        # skip share trims on core compounders and +60% taxable winners where assignment tax dominates)
        t1_is_profit = (t1 > entry) if "LONG" in side else (t1 < entry)
        if has_shares and t1 > 0 and stop > 0 and t1_is_profit and not is_core_cc:
            scale_qty = max(1, qty // 2) if qty >= 2 else qty
            rem_qty = qty - scale_qty
            if "LONG" in side:
                t1_gain = (t1 - entry) * scale_qty
                t1_pct = ((t1 - entry) / entry * 100) if entry > 0 else 0.0
                t2_gain = (t2 - entry) * rem_qty if (rem_qty > 0 and t2 > 0) else 0.0
                t2_pct = ((t2 - entry) / entry * 100) if (entry > 0 and t2 > 0) else 0.0

                if qty >= 2:
                    scale_desc = (
                        f"Set GTC Limit Sell for {scale_qty} share{'s' if scale_qty > 1 else ''} at Target 1 (${t1:.2f}) "
                        f"to lock in {t1_gain:+,.2f} profit ({t1_pct:+.2f}%). "
                        f"Upon fill, immediately advance protective stop on remaining {rem_qty} share{'s' if rem_qty > 1 else ''} "
                        f"to breakeven (${entry:.2f})"
                        + (f" to run risk-free into Target 2 (${t2:.2f}, {t2_pct:+.2f}% / {t2_gain:+,.2f})." if t2 > 0 else ".")
                    )
                else:
                    scale_desc = (
                        f"Target 1 sits at ${t1:.2f} ({t1_pct:+.2f}%). "
                        f"Consider taking profits or trailing stop close to spot upon testing this primary resistance zone."
                    )
            else:
                # SHORT
                t1_gain = (entry - t1) * scale_qty
                t1_pct = ((entry - t1) / entry * 100) if entry > 0 else 0.0
                scale_desc = (
                    f"Cover {scale_qty} share{'s' if scale_qty > 1 else ''} at Target 1 (${t1:.2f}) "
                    f"to bank {t1_gain:+,.2f} ({t1_pct:+.2f}%). Advance stop on remainder to entry (${entry:.2f})."
                )

            ideas.append({
                "id": "scale_out",
                "category": "RISK MANAGEMENT",
                "badge": "SCALE OUT 50%" if qty >= 2 else "TAKE PROFIT",
                "color": "emerald",
                "title": f"Scale Profit at Target 1 (${t1:.2f})",
                "action": scale_desc,
                "metrics": f"T1: ${t1:.2f} ({t1_pct:+.2f}%) | Stop: ${stop:.2f}",
                "rationale": f"T1: ${t1:.2f} ({t1_pct:+.2f}%) | Stop: ${stop:.2f}"
            })

        # 2. Capital Defense / Stop Floor (only when equity shares are held and valid stop exists)
        if has_shares and stop > 0:
            risk_per_sh = abs((spot if spot > 0 else entry) - stop)
            tot_risk = risk_per_sh * qty_f
            risk_pct = (risk_per_sh / (spot if spot > 0 else entry) * 100) if (spot or entry) > 0 else 0.0

            ideas.append({
                "id": "capital_defense",
                "category": "RISK DEFENSE",
                "badge": "CAPITAL FLOOR",
                "color": "rose",
                "title": f"Tactical Stop Defense at ${stop:.2f}",
                "action": (
                    f"Maintain protective stop at ${stop:.2f} (-{risk_pct:.2f}% from {'live spot' if spot > 0 else 'entry'}). "
                    f"Downside distance across {qty_f:g} share{'s' if qty_f > 1 else ''} is ${tot_risk:,.2f} (${risk_per_sh:.2f}/share). "
                    f"Exit or hedge position if a 1D candle closes below ${stop:.2f}."
                ),
                "metrics": f"Risk Floor: ${stop:.2f} (-{risk_pct:.2f}%) | Buffer: ${tot_risk:,.2f}",
                "rationale": f"Risk Floor: ${stop:.2f} (-{risk_pct:.2f}%) | Buffer: ${tot_risk:,.2f}"
            })

        # 3. Options Monetization & Yield Idea
        pj_cc = target.get("parsed_json") if isinstance(target.get("parsed_json"), dict) else {}
        cc_menu = ((pj_cc.get("options_menu") or {}).get("covered_call") or {}) if pj_cc else {}
        ref_px = spot if spot > 0 else cc_entry
        min_cc_k = max(ref_px * (1.06 if is_core_cc else 1.04), t1 if t1 > ref_px else 0.0, t2 if (is_core_cc and t2 > ref_px) else 0.0, cc_entry if cc_entry > ref_px else 0.0)
        strike_desc = f"~${min_cc_k:.2f}+" if min_cc_k > 0 else f"above ${cc_entry:.2f}"
        acct_sfx = f" · {cc_accts_str}" if cc_accts_str else ""
        if contracts_cc >= 1:
            if cc_menu.get("structure") == "COVERED_CALL" and cc_menu.get("summary"):
                try:
                    _credit_total = float(cc_menu.get("credit_total") or 0)
                except (TypeError, ValueError):
                    _credit_total = 0.0
                opt_title = f"Covered Call Ticket ({contracts_cc}x Lot{'s' if contracts_cc > 1 else ''}{acct_sfx})"
                opt_action = str(cc_menu["summary"])
                opt_metrics = f"{contracts_cc}x Strike ${cc_menu.get('short_strike')} · Exp {cc_menu.get('expiration')} · Credit ${_credit_total:.0f} · Touch ~{cc_menu.get('touch_pct')}%"
            else:
                delta_cap = "≤0.15Δ (≤20% touch, core/tax-gain call-away guard)" if is_core_cc else "≤0.25Δ (≤30% touch)"
                opt_title = f"Covered Call Income ({contracts_cc}x Deliverable Lot{'s' if contracts_cc > 1 else ''}{acct_sfx})"
                opt_action = (
                    f"Holding {qty_f:g} shares ({contracts_cc}x deliverable 100-sh lot{'s' if contracts_cc > 1 else ''}{acct_sfx}). "
                    f"Sell {contracts_cc}x 21–45 DTE OTM Call at {strike_desc} ({delta_cap}, skip earnings expiries) "
                    f"to harvest theta while preserving upside and cost basis (${cc_entry:.2f})."
                )
                opt_metrics = f"{contracts_cc}x OTM Call {strike_desc} · {delta_cap}"
            opt_badge = f"COVERED CALL ({contracts_cc}x)"
        elif deliv_cc >= 1:
            opt_title = f"Covered Call Already Active ({deliv_cc}x Covered{acct_sfx})"
            opt_action = f"All {deliv_cc}x deliverable 100-share lot(s){acct_sfx} already have an open short call. Monitor/roll existing short call rather than opening uncovered contracts."
            opt_metrics = f"{deliv_cc}x Lot Already Covered · Roll Only"
            opt_badge = "CC ACTIVE"
        elif pmcc_lots >= 1:
            max_be = max((float(lg.get("breakeven") or 0.0) for lg in pmcc_legs), default=0.0)
            pmcc_floor = max(ref_px * 1.04, t1 if t1 > ref_px else 0.0, max_be)
            opt_title = f"PMCC Short-Call Income ({pmcc_lots}x LEAPS-Backed)"
            opt_action = (
                f"Holding {pmcc_lots}x unencumbered 180+ DTE LEAPS call(s). Sell {pmcc_lots}x 21–45 DTE OTM Call at ~${pmcc_floor:.2f}+ "
                f"(above LEAPS breakeven ${max_be:.2f} so assignment never locks in a net debit loss)."
            )
            opt_metrics = f"{pmcc_lots}x PMCC Short Call >= ${pmcc_floor:.2f} · LEAPS BE ${max_be:.2f}"
            opt_badge = f"PMCC ({pmcc_lots}x)"
        else:
            opt_title = "Options Monetization / Defined Spread"
            t1_target_str = f"targeting ${t1:.2f}" if t1 > 0 else "targeting resistance"
            opt_action = (
                f"Holding {qty_f:g} share{'s' if qty_f > 1 else ''} (<100 shares in any single account). Standard covered calls require 100 shares in one account. "
                f"To monetize without 100 shares: (1) Consider a defined-risk Bull Call Spread ({opt_plan or f'Call Spread {t1_target_str}'}), "
                f"or (2) accumulate to 100 shares in one account for covered call income."
            )
            opt_badge = "ODD-LOT PLAY"

        cc_card = {
            "id": "options_yield",
            "category": "OPTIONS YIELD",
            "badge": opt_badge,
            "color": "cyan",
            "title": opt_title,
            "action": opt_action,
            "metrics": opt_metrics if (contracts_cc >= 1 or deliv_cc >= 1 or pmcc_lots >= 1) else (opt_plan or "Yield Strategy"),
            "rationale": opt_metrics if (contracts_cc >= 1 or deliv_cc >= 1 or pmcc_lots >= 1) else (opt_plan or "Yield Strategy")
        }
        if contracts_cc >= 1 or pmcc_lots >= 1:
            ideas.insert(0, cc_card)
        else:
            ideas.append(cc_card)

        # 4. Retest / Scale-in on Pullback (only if real entry zone and stop exist)
        ez_low = float(target.get("entry_zone_low") or 0.0)
        ez_high = float(target.get("entry_zone_high") or 0.0)
        if ez_low > 0 and ez_high > 0 and stop > 0:
            ideas.append({
                "id": "scale_in",
                "category": "ACCUMULATION",
                "badge": "DIP BUY ZONE",
                "color": "blue",
                "title": f"Demand Retest Pocket (${ez_low:.2f} - ${ez_high:.2f})",
                "action": (
                    f"If price re-tests the ${ez_low:.2f}-${ez_high:.2f} demand pocket and forms a reversal candle with volume absorption, "
                    f"opportunity to scale in an additional {max(1, qty // 2)} share{'s' if (qty // 2) > 1 else ''} "
                    f"using the exact same ${stop:.2f} tactical stop."
                ),
                "metrics": f"Zone: ${ez_low:.2f}-${ez_high:.2f} | Support: ${stop:.2f}",
                "rationale": f"Zone: ${ez_low:.2f}-${ez_high:.2f} | Support: ${stop:.2f}"
            })

    else:
        # STALKING / IN-ZONE CANDIDATE
        ez_low = float(target.get("entry_zone_low") or 0.0)
        ez_high = float(target.get("entry_zone_high") or 0.0)
        stop = float(target.get("tactical_stop") or target.get("stop") or 0.0)
        t1 = float(target.get("target_1") or target.get("t1") or target.get("target") or 0.0)
        t2 = float(target.get("target_2") or target.get("t2") or 0.0)
        breakout = float(target.get("breakout_level") or 0.0)
        entry_type = str(target.get("entry_type") or "").upper()
        entry_max = float(target.get("entry_max") or 0.0)
        verdict = str(target.get("verdict") or target.get("judge_verdict") or "").upper()
        opt_summary = target.get("options_summary") or ""
        opt_struct = target.get("options_structure") or "Bull Call Spread"
        opt_r = target.get("options_r_at_t1")
        opt_valid = bool(opt_summary and "NONE" not in opt_summary.upper() and (opt_r is None or float(opt_r) >= 1.0))

        # ---------------------------------------------------------------------
        # Case 1: DISCIPLINED WAIT / ANTI-CHASE / CASH_SKIP (NO IMMEDIATE ENTRY AT SPOT)
        # ---------------------------------------------------------------------
        is_cash_skip = any(k in verdict for k in ("CASH_SKIP", "AVOID", "STAND_ASIDE", "SKIP"))
        is_no_entry = (
            is_cash_skip
            or entry_type in ("NO_ENTRY", "NONE", "WAIT", "AVOID")
            or "WAIT" in verdict
            or (ez_low <= 0 and ez_high <= 0 and breakout <= 0)
        )
        if is_no_entry and (is_cash_skip or (stop > 0 and t1 > stop)):
            spot_val = spot if spot > 0 else float(target.get("spot") or target.get("close") or 0.0)
            spot_rr_str = ""
            if stop > 0 and t1 > stop and spot_val > stop:
                s_rr = (t1 - spot_val) / (spot_val - stop)
                spot_rr_str = f" (spot R:R is {s_rr:.2f}:1)"

            if entry_max > 0 and stop > 0 and entry_max > stop and t1 > stop:
                action_text = (
                    f"Current spot price (${spot_val:.2f}) does not meet the institutional 2.0:1 Reward-to-Risk floor{spot_rr_str} "
                    f"to Target 1 (${t1:.2f}). Capital is preserved. Anti-chase rule enforced: do NOT buy at market. "
                    f"Wait for a pullback to limit ceiling ${entry_max:.2f} or below to unlock a favorable ≥ 2.0:1 R:R profile."
                    if spot_val > 0 else
                    f"Institutional anti-chase rule enforced: wait for a pullback to limit ceiling ${entry_max:.2f} or below "
                    f"to ensure minimum 2.0:1 Reward-to-Risk ratio to Target 1 (${t1:.2f}) against tactical stop ${stop:.2f}."
                )
                metrics_text = f"Wait for Pullback: ≤ ${entry_max:.2f} | Stop: ${stop:.2f} | Target 1: ${t1:.2f}"
            elif stop > 0 and t1 > stop:
                action_text = (
                    f"Current price{spot_rr_str} does not offer favorable risk-to-reward relative to reference floor "
                    f"${stop:.2f} and Target 1 (${t1:.2f}). Anti-chase discipline enforced: stand aside at market and "
                    f"wait for a pullback into support or a confirmed structural base reclaim."
                )
                metrics_text = f"Ref Floor: ${stop:.2f} | Ref Target: ${t1:.2f}"
            else:
                action_text = (
                    f"No swing entry clears the institutional 2.0:1 R:R floor at ${spot_val:.2f}. "
                    f"Stand aside on unhedged shares here and wait for a pullback to support or base reclaim."
                    if spot_val > 0 else
                    "No swing entry clears the institutional 2.0:1 R:R floor at current price; stand aside until support is tested."
                )
                metrics_text = f"Spot: ${spot_val:.2f} | Verdict: Stand Aside" if spot_val > 0 else "Verdict: Stand Aside"

            ideas.append({
                "id": "disciplined_wait",
                "category": "DISCIPLINED WAIT",
                "badge": "STAND ASIDE" if is_cash_skip else "NO CHASE",
                "color": "blue",
                "title": f"No Immediate Swing Entry at ${spot_val:.2f}" if spot_val > 0 else "Disciplined Stand Aside: Anti-Chase Enforced",
                "action": action_text,
                "metrics": metrics_text,
                "rationale": "Anti-chase discipline: entering above the limit zone degrades R:R below the 2.0:1 desk floor."
            })

            # Defined-risk options alternative (only when R:R >= 1.0 — never pitch sub-1R thin spreads)
            if opt_valid:
                ideas.append({
                    "id": "options_spread",
                    "category": "LEVERAGED VEHICLE",
                    "badge": "DEFINED RISK",
                    "color": "cyan",
                    "title": f"Options Structure: {opt_struct}",
                    "action": opt_summary,
                    "metrics": f"Target 1: ${t1:.2f} | Stop: ${stop:.2f}" if (t1 > 0 and stop > 0) else opt_struct,
                    "rationale": "Defined-risk options vehicle allows asymmetric participation while capping capital risk."
                })

            if stop > 0:
                ideas.append({
                    "id": "invalidation",
                    "category": "RISK DEFENSE",
                    "badge": "INVALIDATION",
                    "color": "rose",
                    "title": f"Structural Invalidation below ${stop:.2f}",
                    "action": (
                        f"If a daily candle closes below ${stop:.2f}, the underlying recovery/accumulation thesis is dead. "
                        f"Cancel all resting limit orders and do not initiate long exposure."
                    ),
                    "metrics": f"Stop Level: ${stop:.2f}",
                    "rationale": f"Stop Level: ${stop:.2f}"
                })
            return ideas

        # ---------------------------------------------------------------------
        # Case 2: MOMENTUM BREAKOUT TRIGGER
        # ---------------------------------------------------------------------
        if entry_type == "BREAKOUT" or (breakout > 0 and (ez_low <= 0 or breakout >= ez_high)):
            if stop > 0 and breakout > stop and t1 > breakout:
                risk_per_sh = abs(breakout - stop)
                reward_per_sh = abs(t1 - breakout)
                rr_ratio = (reward_per_sh / risk_per_sh) if risk_per_sh > 0 else 0.0

                ideas.append({
                    "id": "breakout_entry",
                    "category": "ENTRY SETUP",
                    "badge": "BUY STOP",
                    "color": "emerald",
                    "title": f"Momentum Breakout Trigger at ${breakout:.2f}",
                    "action": (
                        f"Place Buy Stop-Market order at ${breakout:.2f} on confirmation of volume expansion. "
                        f"Risk ${risk_per_sh:.2f}/sh against tactical stop ${stop:.2f} to capture ${reward_per_sh:.2f}/sh upside "
                        f"to Target 1 (${t1:.2f}). Reward/Risk ratio is 1 : {rr_ratio:.2f}."
                    ),
                    "metrics": f"Trigger: ${breakout:.2f} | Stop: ${stop:.2f} | R:R 1:{rr_ratio:.2f}",
                    "rationale": f"Trigger: ${breakout:.2f} | Stop: ${stop:.2f} | R:R 1:{rr_ratio:.2f}"
                })

                if opt_summary and "NONE" not in opt_summary.upper():
                    ideas.append({
                        "id": "options_spread",
                        "category": "LEVERAGED VEHICLE",
                        "badge": "DEFINED RISK",
                        "color": "cyan",
                        "title": f"Options Structure: {opt_struct}",
                        "action": opt_summary,
                        "metrics": f"Target 1: ${t1:.2f} | Target 2: ${t2:.2f}" if t2 > 0 else f"Target 1: ${t1:.2f}",
                        "rationale": f"Target 1: ${t1:.2f}"
                    })

                ideas.append({
                    "id": "invalidation",
                    "category": "RISK MANAGEMENT",
                    "badge": "INVALIDATION",
                    "color": "amber",
                    "title": f"Cancel & Invalidate below ${stop:.2f}",
                    "action": (
                        f"If spot closes below ${stop:.2f} on a daily bar, cancel breakout trigger orders."
                    ),
                    "metrics": f"Stop Level: ${stop:.2f}",
                    "rationale": f"Stop Level: ${stop:.2f}"
                })
                return ideas

        # ---------------------------------------------------------------------
        # Case 3: GENUINE INVALID GEOMETRY (CORRUPTED / MISSING LEVELS)
        # ---------------------------------------------------------------------
        if stop <= 0 or t1 <= 0 or stop >= t1 or (ez_low > 0 and stop >= ez_low) or (ez_high > 0 and ez_high >= t1) or (ez_low <= 0 and ez_high <= 0):
            ideas.append({
                "id": "invalid_geometry",
                "category": "INVALID GEOMETRY",
                "badge": "INVALID SETUP",
                "color": "amber",
                "title": "Invalid or Incomplete Trade Levels",
                "action": "Deterministic trade levels are missing or invalid (stop >= entry or entry >= target). No trade recommended.",
                "metrics": f"Entry: ${ez_low:.2f}–${ez_high:.2f} | Stop: ${stop:.2f} | Target: ${t1:.2f}",
                "rationale": "Level gate requires valid stop < entry_low <= entry_high < target_1.",
            })
            return ideas

        # ---------------------------------------------------------------------
        # Case 4: STANDARD RESTING LIMIT BUY IN ACCUMULATION ZONE
        # ---------------------------------------------------------------------
        risk_per_sh = abs(ez_high - stop)
        reward_per_sh = abs(t1 - ez_high)
        rr_ratio = (reward_per_sh / risk_per_sh) if risk_per_sh > 0 else 0.0

        ideas.append({
            "id": "limit_entry",
            "category": "ENTRY SETUP",
            "badge": "LIMIT BUY",
            "color": "emerald",
            "title": f"Resting Limit Buy in Zone (${ez_low:.2f} – ${ez_high:.2f})",
            "action": (
                f"Place resting GTC Limit Buy order between ${ez_low:.2f} and ${ez_high:.2f}. "
                f"Risk ${risk_per_sh:.2f}/sh to capture ${reward_per_sh:.2f}/sh upside to Target 1. "
                f"Risk/Reward ratio is 1 : {rr_ratio:.2f}."
            ),
            "metrics": f"Zone: ${ez_low:.2f}–${ez_high:.2f} | R:R 1:{rr_ratio:.2f}",
            "rationale": f"Zone: ${ez_low:.2f}–${ez_high:.2f} | R:R 1:{rr_ratio:.2f}"
        })

        if opt_summary and "NONE" not in opt_summary.upper():
            ideas.append({
                "id": "options_spread",
                "category": "LEVERAGED VEHICLE",
                "badge": "DEFINED RISK",
                "color": "cyan",
                "title": f"Options Structure: {opt_struct}",
                "action": opt_summary,
                "metrics": f"Target 1: ${t1:.2f} | Target 2: ${t2:.2f}" if t2 > 0 else f"Target 1: ${t1:.2f}",
                "rationale": f"Target 1: ${t1:.2f} | Target 2: ${t2:.2f}" if t2 > 0 else f"Target 1: ${t1:.2f}"
            })

        ideas.append({
            "id": "invalidation",
            "category": "RISK MANAGEMENT",
            "badge": "INVALIDATION",
            "color": "amber",
            "title": f"Cancel & Invalidate below ${stop:.2f}",
            "action": (
                f"If spot closes below ${stop:.2f} on a daily bar, the structural accumulation thesis is dead. "
                f"Cancel all resting limit orders."
            ),
            "metrics": f"Stop Level: ${stop:.2f}",
            "rationale": f"Stop Level: ${stop:.2f}"
        })

    return ideas
