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
        qty = int(pos_data.get("quantity") or 1)
        raw_entry = pos_data.get("average_price") or target.get("entry_price")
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

        # 1. Scale-Out & Profit Taking Idea (only if valid target and stop exist)
        if t1 > 0 and stop > 0:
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
                        f"to lock in +${t1_gain:.2f} profit (+{t1_pct:.2f}%). "
                        f"Upon fill, immediately advance protective stop on remaining {rem_qty} share{'s' if rem_qty > 1 else ''} "
                        f"to breakeven (${entry:.2f})"
                        + (f" to run risk-free into Target 2 (${t2:.2f}, +{t2_pct:.2f}% / +${t2_gain:.2f})." if t2 > 0 else ".")
                    )
                else:
                    scale_desc = (
                        f"Target 1 sits at ${t1:.2f} (+{t1_pct:.2f}%). "
                        f"Consider taking profits or trailing stop close to spot upon testing this primary resistance zone."
                    )
            else:
                # SHORT
                t1_gain = (entry - t1) * scale_qty
                t1_pct = ((entry - t1) / entry * 100) if entry > 0 else 0.0
                scale_desc = (
                    f"Cover {scale_qty} share{'s' if scale_qty > 1 else ''} at Target 1 (${t1:.2f}) "
                    f"to bank +${t1_gain:.2f} (+{t1_pct:.2f}%). Advance stop on remainder to entry (${entry:.2f})."
                )

            ideas.append({
                "id": "scale_out",
                "category": "RISK MANAGEMENT",
                "badge": "SCALE OUT 50%" if qty >= 2 else "TAKE PROFIT",
                "color": "emerald",
                "title": f"Scale Profit at Target 1 (${t1:.2f})",
                "action": scale_desc,
                "metrics": f"T1: ${t1:.2f} (+{t1_pct:.2f}%) | Stop: ${stop:.2f}",
                "rationale": f"T1: ${t1:.2f} (+{t1_pct:.2f}%) | Stop: ${stop:.2f}"
            })

        # 2. Capital Defense / Stop Floor (only if valid stop exists)
        if stop > 0:
            risk_per_sh = abs(entry - stop)
            tot_risk = risk_per_sh * qty
            risk_pct = (risk_per_sh / entry * 100) if entry > 0 else 0.0

            ideas.append({
                "id": "capital_defense",
                "category": "RISK DEFENSE",
                "badge": "CAPITAL FLOOR",
                "color": "rose",
                "title": f"Tactical Stop Defense at ${stop:.2f}",
                "action": (
                    f"Maintain protective stop at ${stop:.2f} (-{risk_pct:.2f}% from entry). "
                    f"Total max capital at risk across {qty} share{'s' if qty > 1 else ''} is capped at ${tot_risk:.2f} (${risk_per_sh:.2f}/share). "
                    f"Exit position if a 1D candle closes below ${stop:.2f}."
                ),
                "metrics": f"Risk Floor: ${stop:.2f} (-{risk_pct:.2f}%) | Max Risk: ${tot_risk:.2f}",
                "rationale": f"Risk Floor: ${stop:.2f} (-{risk_pct:.2f}%) | Max Risk: ${tot_risk:.2f}"
            })

        # 3. Options Monetization & Yield Idea
        contracts_cc = int(qty // 100)
        is_core_cc = sym in ("GOOGL", "GOOG", "AMZN")
        pj_cc = target.get("parsed_json") if isinstance(target.get("parsed_json"), dict) else {}
        cc_menu = ((pj_cc.get("options_menu") or {}).get("covered_call") or {}) if pj_cc else {}
        ref_px = spot if spot > 0 else entry
        min_cc_k = max(ref_px * (1.06 if is_core_cc else 1.04), t1 if t1 > ref_px else 0.0, t2 if t2 > ref_px else 0.0)
        strike_desc = f"~${min_cc_k:.2f}+" if min_cc_k > 0 else f"above ${entry:.2f}"
        if contracts_cc >= 1:
            if cc_menu.get("structure") == "COVERED_CALL" and cc_menu.get("summary"):
                opt_title = f"Covered Call Ticket ({contracts_cc}x Lot{'s' if contracts_cc > 1 else ''})"
                opt_action = str(cc_menu["summary"])
                opt_metrics = f"Strike ${cc_menu.get('short_strike')} · Exp {cc_menu.get('expiration')} · Touch ~{cc_menu.get('touch_pct')}%"
            else:
                delta_cap = "≤0.15Δ (≤20% touch, core compounder call-away guard)" if is_core_cc else "≤0.25Δ (≤30% touch)"
                opt_title = f"Covered Call Income ({contracts_cc}x Deliverable Lot{'s' if contracts_cc > 1 else ''})"
                opt_action = (
                    f"Holding {qty} shares unlocks {contracts_cc}x covered call contract{'s' if contracts_cc > 1 else ''}. "
                    f"Sell {contracts_cc}x 21–45 DTE OTM Call at {strike_desc} ({delta_cap}, skip earnings expiries) "
                    f"to harvest theta while preserving upside."
                )
                opt_metrics = f"{contracts_cc}x OTM Call {strike_desc} · {delta_cap}"
            opt_badge = f"COVERED CALL ({contracts_cc}x)"
        else:
            opt_title = "Options Monetization / Defined Spread"
            t1_target_str = f"targeting ${t1:.2f}" if t1 > 0 else "targeting resistance"
            opt_action = (
                f"Holding {qty} share{'s' if qty > 1 else ''} (odd-lot). Standard covered calls require 100 shares. "
                f"To monetize or leverage this move without 100 shares: (1) Consider a defined-risk Bull Call Spread ({opt_plan or f'Call Spread {t1_target_str}'}), "
                f"or (2) accumulate to 100 shares for regular covered call income."
            )
            opt_badge = "ODD-LOT PLAY"

        ideas.append({
            "id": "options_yield",
            "category": "OPTIONS YIELD",
            "badge": opt_badge,
            "color": "cyan",
            "title": opt_title,
            "action": opt_action,
            "metrics": opt_metrics if contracts_cc >= 1 else (opt_plan or "Yield Strategy"),
            "rationale": opt_metrics if contracts_cc >= 1 else (opt_plan or "Yield Strategy")
        })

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
