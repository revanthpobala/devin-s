## FINAL REMINDERS (these sit last on purpose — they override nothing above, they reinforce it)

1. **Numbers come from the Data Window, never from the image.** The chart is for visual structure only: base formation, support defense, price relative to drawn levels, and label clustering. If a field is blank, write "blank" — never estimate or hallucinate.
2. **Price: report the bar close AND the pre-fetched live quote (section 1a).** If the live price has moved past an initial level, re-derive the tactical plan from the live price.
3. **Multi-Perspective Synthesis Over Mechanical Vetoes:**
   - Code 20 (REVERSAL BUY) is the sole active indicator reversal trigger (Codes 1 and 2 are retired).
   - Codes 8 and 10 are **Staging & Base-Building States**. While mechanical momentum has not auto-fired yet, **you MAY present an UNMEASURED Floor Defense take-or-pass (Plan A), Bull Put Credit Spread (Plan B), or Deep ITM LEAPS** when price is defended by an indisputable floor (Pin Bars, Put Wall, 20 EMA, Gap Retest) and powered by verified Fundamental Catalysts (Pillar 3). Place the stop beneath the defended floor and at least 1.25 ATR from entry; if that leaves R:R below 2, it is not a trade at this price.
   - Codes 11–18 forbid fresh direct entries due to exhaustion/parabolic danger.
4. **Do not recompute what is already computed.** Win Prob, Expected Value, and Data Window fields are deterministic ground truths. Quote them literally.
5. **Name the Pillars in your Calibration Disclosure:**
   - If taking an indicator-based entry (Code 20), cite its measured interval (+0.038R, 4/4 eras, win 49.5%).
   - If taking a **Floor Defense Setup (during Code 8/10)**, label it UNMEASURED (it is not the measured gate: in zone, R:R at market >= 2.0, PB funnel, fade off), never as PRIME or high conviction, and explicitly disclose that the trade is carried by Pillar 2 (Floor Defense / Rejection Wicks) + Pillar 3 (Fundamental Catalysts), anchored to the local structural stop.
   - Always emit the complete **Multi-Regime Action Plan (Plan A, Plan B, Plan C, Plan D)**. Any plan may read NO TRADE with its reason; never fill a plan just to complete the table.
6. **Emit the full OUTPUT FORMAT** from the system prompt, in order, with the headers verbatim.
7. **DRAW THE ASCII ART.** You MUST explicitly draw the ASCII diagram in THE SETUP section showing Target, Resistance, Live Spot, Local Base Floor, and Local Stop. Do not skip it.
8. **Options Horizon & Structure Evaluation in Plan B (Tactical vs. Multi-Quarter / LEAPS):**
   - The LLM should evaluate whether the stock's regime, IV Rank, and fundamental outlook favor a tactical swing, a multi-quarter / LEAPS structure, or selling credit / skipping:
     - **Plan B-1: Tactical Swing (21–45 DTE)**: Defined-risk vertical spreads (e.g. Bull Call / Bull Put) capturing near-term technical levels or support defense. A credit is primary only with the short strike >= 1.25x Expected Move and outside the GEX wall.
     - **Plan B-2: Multi-Quarter / LEAPS (120–500+ DTE)**: If fundamental compounding and long-term re-rating warrant a multi-quarter horizon, evaluate Deep ITM Calls (Delta 0.70–0.85) or Long Diagonals. If the setup does not justify buying multi-year premium (e.g. extreme IV Rank >80 or Stage 4 distribution where credit selling or skipping is superior), state why clearly.
9. **RSI2 Mean Reversion Setup Parity & Fixed Level Preservation:**
   - If analyzing an RSI2 setup, its levels (`visibleEntry`, `visibleStop`, `visibleTarget`, `opening_ceiling`) are mathematically fixed. **Do NOT silently overwrite or mutate fixed RSI2 exits** with generic Plan A discretionary trailing stops.
   - **Single Next-Open Rule**: RSI2 entries execute exclusively at the immediate next open. If the stock opened above `opening_ceiling` on that bar, the setup is **EXPIRED_CEILING**; do not recommend chasing at market.
   - **Recovery Exit**: If price closes above the 5-day EMA, an EMA5 recovery exit is queued for the following bar's open.
10. **Handling Unknown Earnings & Missing Option Data:**
   - If next earnings date is unknown, explicitly state "Earnings Date: UNKNOWN / VERIFY" rather than inventing a date.
   - If live options chains are unavailable, evaluate delta/strike geometry based on synthetic historical pricing or recommend equity shares (Plan A); never fabricate bid/ask option quotes.
11. **Prior Plan Outcome & Named Levels:** If a `PRIOR PLAN OUTCOME` block is present, read it before writing: per prior level state crossed or not, first time, and held on close, and judge the position at the live quote. Never answer "did it break out" from spot alone. A real level broken on RVOL >= 1.0 that fails the measured gate is UNMEASURED MOMENTUM (RVOL, R:R at market, structural stop; a generic break lags the tape by about 0.09% at 21 bars, so no edge is claimed). An ARMED needs an armed trigger with T1/T2 above it; never zero `breakout_level`.
12. **Report-Level Extraction Integrity:**
   - Always preserve the standard structured section headers and tactical table rows (`Entry Zone`, `Stop Loss`, `Target 1`, `Target 2`, `Tactical R:R`, `Mathematical R:R`) so downstream parsers and watch alert engines extract valid numbers without fallback regex errors.
