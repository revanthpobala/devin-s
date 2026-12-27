# Experiment Plan: Lessons from "The volatility trade on NQ"

**Date:** 2026-12-26  
**Status:** Phase A COMPLETE (2026-12-26) — **ALL VARIANTS FAIL at 2 bps RT; ship nothing.** (Read-only; no live changes.)  
**Source reviewed:** Excerpts of *"The volatility trade on NQ"* (pages 1–2, 5, and 6 of 10; `volatility_trade.py` not present in this repo)

---

## 1. Source Claim Evaluation Summary

**Verdict:** The NQ volatility-trade rules are internally consistent and reproducible, but the evidence shown does **not** validate a live-tradable edge.

- **Reproducible math:**
  - `2014–2024`: `+$109,005` long + `+$65,359` short = `+$174,364` (`+$15,851/yr`); 31.50% WR (rounds to 32%) at `+$546 / -$181` matches `+$48/trade` (PF `~1.39`).
  - `Checked days` (`384` trades ≈ 59 wks / 1.13 yrs at 6.5/wk): `+$1,665` long + `+$652` short = `+$2,317` (`+$6.03/trade`, PF `~1.05`).
  - August 20, 2025 worked example reproduces to ≤0.002 across `1R=64.30`, `full_size=3.89 MNQ`, `Gap=-0.171`, `Last=+1.136`, `Reading`, `Exit=Risk-1.5`, and size; net result `+$342.56` after giving back `$299` (`46.4%`) from the 10:50 MFE (`+$644`).
- **Why the claim fails:**
  1. **Out-of-sample-like collapse:** `Checked days` expectancy dropped **87.5%** (`+$48 → +$6`, `+0.096R → +0.012R`), avg winner shrank **28.2%** (`+$546 → +$392`) while avg loser barely moved (`-$181 → -$173`), max drawdown (`$5,848`, 11.7R) was **2.52× net profit**, and even the impossible binary-SD lower bound (`$264`) gives `t ≈ 0.45` (95% CI `-$20.5` to `+$32.5/trade`).
  2. **In-sample contamination:** Page 6 states the Risk divisor (`0.02684018`) — controlling both sizing and the exit line (`59%` of exits) — was fitted on **2014–2024**, the same window reported as the headline table.
  3. **Zero slippage buffer:** `$1.22` RT/MNQ is commission/exchange fee only. At `$0.50`/tick on 2–3 MNQ, `1–2 ticks/side` slippage costs `$2–$6/trade` (33–100% of `+$6`). Stops fill cleanly at the stop price/open without stop-market slippage, and CME did not launch **MNQ** until **May 6, 2019**.
  4. **Structural quirks:** Noisy 14-day `Usual move` (Aug 20 dropped from `71.5` at 9:50 to `64.6` at 9:55), early-session `Past`/`Hour` collinearity (both measure `price - open` until 10:30), discontinuous `0.4` clip + whole-micro floor (`1.404 → 1.556 → 2 MNQ`), razor-thin exit margins (`0.286` vs `0.278` at 11:10), and strong long skew (`62.5%` / `71.9%` of PnL).
  5. **Missing evidence:** Pages 2–4 and 7–10, `volatility_trade.py`, exact dates/definition of `Checked days` and *"at the real quote"*, `2010–2013` results, full `2025–2026` results, ablation vs plain noise-area entry, parameter sensitivity, and roll impact on `Checked days`.
- **Reproducibility ≠ validity:** *"All 5,462 trades came out the same, to the dollar"* proves two scripts match on identical assumptions, not that the edge survives live execution.

---

## 2. Current Repo Baseline (Relevant Files)

Existing cached 5m data ready to reuse (no Databento needed for initial ETF testing):
- `data/research/bars5m_SPY_2y.csv`
- `data/research/bars5m_QQQ_2y.csv`
- `data/research/bars5m_IWM_2y.csv`
- `data/research/bars5m_SMH_2y.csv`

Current benchmark in `data/research/index_rule_labels.json` (`2024-11-15..2026-11-23`, 2,028 ETF-sessions):
- `INDEX_INTRADAY_STRUCT`: `measured=false`, `n=924`, `mean_r=-0.234`, `median_r=-0.7386`, `win_rate=0.3636`, `fire_rate=0.4556`
  - `year_1=-0.219`, `year_2=-0.2509`
  - `half_a_spy_qqq=-0.2888`, `half_b_iwm_smh=-0.1881`
  - `MORNING=-0.2434`, `POWER=-0.238`, `MIDDAY=-0.0541`

Key code locations:
- `src/logic/intraday_engine.py`: Python port of `revanth-weekly-direction.pine` (`Z=104`, `ENTRY_MINUTES=30`, 5 correlated z-scores in `net`, 5-session volume lookback, ATR-based `plan` stop + `hv/sqrt(252)` cap); `replay()` (lines 259–274) computes `best` (MFE) for trailing stop, discards it, fills at close, and charges zero fees/slippage.
- `scripts/research/index_intraday_study.py`: `15m OR` + VWAP + 1-day-prior `prev_bars[:i+1]` RVOL + trigger-bar close entry + fixed `2R` target + `COST_K=0.0005` (10 bps RT).
- `src/tracking/suggestion_scorer.py`: `ROUND_TRIP_FEES_BPS=10`, tracks `mae_r` (lines 261–292), does not yet track `mfe_r` / giveback.
- `src/tracking/intraday_stats.py`: separates `pine_exit_r` vs live `exit_r`, tracks `gap_r` and `fill_slippage_mean_r`, fences test data with `INTRADAY_LIVE_RECORD_START`.
- `src/tracking/forward_log.py`: `UNMEASURED` fail-closed registry requiring `n >= 200` forward observations.
- `src/tracking/option_quote_log.py`: captures live option chains (`SUGGESTED` + daily post-close `MARK`).
- `src/tracking/paper_0dte.py`: recently added/hardened (`ea4950c`, `c5335ef`) paper-only 0DTE logger with `quote_r` timing and lag stats.

---

## 3. Planned Experiments & Improvements

### Phase A — Read-only 5m ablation study (in `experimenting/`)
Build a standalone read-only script against the cached 2y 5m ETF CSVs (`SPY`, `QQQ`, `IWM`, `SMH`) — **no changes to live trading or `index_rule_labels.json`** — testing one variable at a time:

1. **Baseline (`V0`):** Current `INDEX_INTRADAY_STRUCT` (`15m OR`, close fill, `2R` cap, 1-day RVOL). Confirm reproduction of `n≈924`, `mean_r≈-0.234`.
2. **Execution realism + uncapped exit (`V1`):** Next-bar open fill, keep `15m OR`, remove `2R` target (compare EOD `15:45` flat vs `1R`-activated trail vs both).
3. **Time-of-day usual-move band (`V2`):** Replace flat `15m OR` with rolling prior 14–20 session `usual_move[t]` (`|close_t - open| / open`, testing mean vs median to reduce 14-day noise) and rolling 14–20 session same-time-of-day RVOL.
4. **Continuous realized-vol exit / sizing (`V3`):** Add realized intraday vol (`RMS of 5m returns / usual_range`, **no** arbitrary magic constants fitted on the evaluation window; fit any scaling constants strictly on `year_1` only and evaluate on `year_2`). Compare continuous sizing vs discrete tiers.

**Required output per variant:**
- `n`, `fire_rate`, `mean_r`, `median_r`, `win_rate`, profit factor, max drawdown in R
- Splits by `year_1` vs `year_2`, `SPY+QQQ` vs `IWM+SMH`, long vs short, and exit reason (signal / stop / EOD)
- **MFE giveback:** `% of trades reaching +1R` and `% of those closing with <50% of peak MFE`
- **Cost/slippage stress:** `0`, `5`, `10` (repo default), `15`, and `20` bps RT + adverse stop slippage test
- **Winner-shrinkage sensitivity:** impact of `-25%` / `-30%` avg winner size on expectancy

### Phase B — Measurement & parity upgrades (separate PRs, only after Phase A or as standalone tooling)
1. **Add `mfe_r` and giveback reporting** to `src/tracking/suggestion_scorer.py` and `src/tracking/intraday_stats.py` (alongside existing `mae_r`, exit-reason split, and max drawdown in R).
2. **Bring `src/logic/intraday_engine.py:replay()` to net-R parity:** next-bar open fills, `COST_K=0.0005` default cost, and structured return dict (`r_net`, `mfe_r`, `mae_r`, `exit_reason`).
3. **Extend entry-time NBBO quote capture** beyond `paper_0dte.py` (which already covers `quote_r` timing for paper 0DTE) and `option_quote_log.py` (options only) so other intraday/swing forward-logged lanes record bid/ask spread + next-open price at trigger time.
4. **Golden single-day trace fixture:** Keep a worked step-by-step table (timestamp, inputs, signal value, threshold, fill) as a regression test verifying Python == Pine == live alerts (addresses the `-0.13R` Pine vs `-4.68R` live gap documented in `intraday_stats.py`).

---

## 4. Pre-Registered Gates & Guardrails

- **No in-sample leak:** Any calibration/normalization constant must be fit strictly on the training split (e.g., `year_1` or earlier), never on the reported headline period.
- **No magic-constant copying:** Do **not** port the PDF's fitted NQ numbers (`0.75558678`, `risk - 1.5`, `[-4, 4]`, `1/3–2/3–1`, `[0.4, 2.5]`, `-$500` stop, reversed prior day). Test principles via clean ablations.
- **Minimum pass bar before promoting any rule out of `UNMEASURED`:**
  - `mean_r > 0` net of `COST_K = 0.0005` (10 bps RT) in **both** `year_1` and `year_2`, and **both** `SPY+QQQ` and `IWM+SMH`
  - `n >= 200` fills, `median_r >= 0` (or explicit right-tail review if lower WR with positive expectancy survives `-25%` winner-shrinkage and `15` bps RT)
  - Long-only vs short-only reported separately so passive bull-market drift is visible
  - Note: 2-year Alpaca IEX 5m bars are **one market era**; even a passing variant still ships `UNMEASURED` in `forward_log.py` until `n >= 200` live/paper forward observations accrue.

---

## 5. What We Already Do Better (Keep Unchanged)

- Pre-registered multi-half gates & fail-closed `UNMEASURED` registry (`src/tracking/forward_log.py`, `data/research/index_rule_labels.json`)
- Live account R vs indicator R + `fill_slippage_mean_r` tracking (`src/tracking/intraday_stats.py`)
- Stricter default cost model (`10 bps` RT vs fee-only `$1.22` MNQ)
- Clean live-record boundary (`INTRADAY_LIVE_RECORD_START`)

---

## 6. Phase A Results & Verdict (2026-12-26 — Read-Only)

**Verdict: FAIL across every variant (`V0`, `V1`, `V1_trail`, `V2`, `V3`) — ship nothing.**  
Script: `experimenting/phase_a_volatility_ablation.py` · Artifact: `experimenting/phase_a_volatility_ablation.json`  
Dataset: `2,028` ETF-sessions (`2024-11-13..2026-11-23`, `SPY/QQQ/IWM/SMH`, midpoint `2025-11-28`, `B=5000` day-clustered bootstrap).  
Baseline parity: `V0` @ `10 bps` RT reproduced `index_rule_labels.json` (`n=924, mean_r=-0.2340`).

| Variant | n | Unit | 0 bps | 1 bps | 2 bps | 5 bps | 10 bps | 95% Day-Boot CI @ 2 bps | Gate @ 2 bps |
|---|---:|---|---:|---:|---:|---:|---:|---|---|
| **V0** (OR, close, 2R) | 924 | R | `+0.0184` | `-0.0069` | **`-0.0321`** | `-0.1078` | `-0.2340` | `[-0.1271, +0.0655]` | **FAIL** (neg overall, y1, y2, both pairs) |
| **V1** (OR, next-open, no 2R) | 921 | R | `+0.0030` | `-0.0221` | **`-0.0472`** | `-0.1224` | `-0.2479` | `[-0.1628, +0.0746]` | **FAIL** (neg overall, y1, y2, both pairs) |
| **V1_trail** (ref: +1R trail) | 921 | R | `+0.0510` | `+0.0259` | **`+0.0008`** | `-0.0745` | `-0.1999` | `[-0.0904, +0.0946]` | **FAIL** (`y2=-0.0131`, `SPY+QQQ=-0.0224`) |
| **V2** (14d band+VWAP, 30m) | 1713 | bps | `+1.91` | `+0.91` | **`-0.09`** | `-3.09` | `-8.09` | `[-4.80, +5.17]` *(R: `-0.0112`)* | **FAIL** (`y1=-0.25`, `IWM+SMH=-1.52`) |
| **V3** (V2 + RV ≥ 1.25×) | 670 | bps | `+2.79` | `+1.79` | **`+0.79`** | `-2.21` | `-7.21` | `[-9.46, +12.98]` *(R: `-0.0197`)* | **FAIL** (`IWM+SMH=-1.20`, `cal 2025=-1.69`) |

Even at **0 bps** round-trip, no variant's 95% day-clustered CI clears zero. MFE ≥ 1R giveback (`>50%` of peak lost) stayed high (`32.2%` V0, `50.5%` V1, `54.1%` V1_trail, `54.0%` V2, `58.8%` V3). No live rule changes made; `index_rule_labels.json` untouched.
