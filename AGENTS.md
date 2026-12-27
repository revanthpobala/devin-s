# Stock Market Agents

## Always-On Rules

- **`.env` and `service_account.json` are STRICTLY OFF-LIMITS (NEVER READ OR MODIFY).** Never read, open, grep, glob, diff, print, or inspect `.env` (or `.env.local` / `.env.production` / `.env.development`) or `service_account.json` (or any `*service_account*.json` file) via any tool (`read`, `edit`, `write`, `grep`, `find_file_by_name`, shell/Python/PowerShell commands, `dotenv_values()`, or subagents) — even if `.env` is open in the IDE. Inspect `.env.template` or `src/config.py` instead when checking variable names.
- **Never delete files or folders without explicit permission first.** Always ask for confirmation before any destructive operation, including deletions, overwrites, or irreversible file changes.
- **Never redirect to `NUL` / `nul` from the bash tool.** Shell commands run under Git Bash, where `> NUL` and `2>NUL` create a real file named `NUL` in the working directory (a Windows-reserved name that normal tools cannot delete; verified 2026-12-02: PowerShell `Remove-Item '\\?\...\NUL'` silently hits the NUL *device* and does NOT delete the file — the reliable removal is `del "\\?\D:\My-Projects\Stock\NUL"` inside a `.bat` file run via `cmd //c file.bat`, and MSYS2 bash collapses `\\` in arguments so the `.bat` file indirection is required). Use `/dev/null` in bash. `>nul` is only correct inside `.bat`/`cmd` files.
- **Playwright is already available locally.** Never attempt to download, install, or fetch Playwright binaries or driver archives from external CDNs (e.g. Azure, Akamai, or Verizon CDN 404s). Use the local Playwright installation (`playwright 1.61.0`) and local Chrome/Chromium binaries directly via Python scripts.

## Parallel Agents (one worktree per agent)

Two agents editing `D:\My-Projects\Stock` on `main` overwrite each other's uncommitted work — the tree carries 150+ dirty files at any time, so an edit is only as safe as the last commit.

- **One agent, one worktree, one branch.** `main` is the integration branch; nobody edits it directly while another agent is working.
  - Agent A: `D:\My-Projects\Stock` (branch `main`, or its own `agent/a` worktree).
  - Agent B: `D:\My-Projects\Stock-b` on branch `agent/b` (already created: `git worktree add -b agent/b D:\My-Projects\Stock-b main`).
- **Point the agent at its own path before it starts** — a worktree is only isolation if the process `cwd` is inside it.
- **Commit small and often** (`git add -A && git commit`). With two agents there is no merge-free alternative: an uncommitted edit is the only thing another process can silently destroy.
- **Merge through `main` only** (`git checkout main && git merge --no-ff agent/b`), never by copying files between worktrees.
- Shared state (`data/*.db`, `reports/`, `logs/`) is **not** isolated by worktrees: keep write jobs (`run_continuous_screener`, `run_watch_alerts`, `main.py --loop`) on one machine/worktree only.


---

## Email Alert Ingestor

**Purpose**: Core application logic for TradingView Alert Ingestor. Polls Gmail for alerts and routes them through position state, Sheets logging, and local LLM analysis.

**Entry Point**: `main.py`

**Capabilities**:
- Polls Gmail for TradingView alerts every `POLLING_INTERVAL` seconds during market hours
- Routes alerts through `PositionManager` (entry opens position + monitor thread, exit closes position + stops thread)
- Logs alerts to Google Sheets with full context (price, news, LLM decision)
- Runs local LLM inference (`gems/revanth-0dte.md` rules card) for every incoming alert, with the pre-alert open-position snapshot + live quote/VIX + Alpaca/Finnhub news injected as context
- Supports Swing (screener candidates via `survivors.json`) and Intraday strategies
- Rehydrates open positions from `data/positions.json` on restart

**Usage**:
```bash
# Continuous loop mode (run by orchestrator)
python main.py --loop

# One-shot processing mode
python main.py --once
```

**One-Click Launch**: `scripts/launchers/start_tracker.bat`

**Config**:
- `POLLING_INTERVAL` — seconds between Gmail polling cycles
- `POSITION_POLL_INTERVAL` — seconds between quote polls per open position (default 60)

---

## Market Orchestrator

**Purpose**: Coordinate all services and manage the overall trading workflow based on market hours.

**Entry Point**: `run_market_orchestrator.py`

**Capabilities**:
- Monitors market hours (7:15 AM - 2:30 PM MT / 9:15 AM - 4:30 PM ET Mon-Fri, covering NYSE/NASDAQ RTH plus pre-market warm-up & settlement)
- Starts/stops `llama-cpp-server` on port 8000 (Qwen3.5-9B-Q8_0.gguf, `-c 32768`, `--parallel 3`, `--reasoning off`)
- Starts/stops Email Alert Ingestor (`main.py --loop`)
- Watchdog: restarts wedged LLM server if `/health` becomes unresponsive
- Detects externally-managed LLM server on port 8000 (uses it instead of starting local)
- Frees all GPU/system resources outside market hours

**Usage**:
```bash
python run_market_orchestrator.py

# One-click (applies sleep prevention first)
scripts\launchers\start_market.bat
```

**Workflow**:
- Market Open: Starts LLM server + Email Alert Ingestor
- Market Close / Weekends: Terminates all services

---

## Swing Research Agent

**Purpose**: Scrape TradingView charts and generate survivor lists for swing trade candidates.

**Entry Point**: `run_swing_research.py`

**Capabilities**:
- Deterministic Cascade (`src/logic/deterministic_cascade.py`) → survivor list from the Trades sheet
- SPX mode: load all S&P 500 constituents from `EveryDay/SPX-constituents.csv` (1-year history) into the SWING-SPX sheet
- Parallel TradingView chart scraping via Playwright + Chrome profiles (`src/data/tv_scraper.py`, `src/logic/process_survivor.py:scrape_survivor_task`) — only the EXISTING profiles are used, and only the ones signed into TradingView are assigned: the saved chart layout (`chart/jPAQSlZC/`) is private, so a signed-out profile gets "Can't open this chart layout" (no canvas) and its scrape fails. `tv_scraper.signed_in_profiles()`/`rank_profiles_signed_in_first()` detect the `sessionid` cookie read-only and rank accordingly; signed-out profiles are never deleted, just never assigned (and the canvas failure names the profile)
- Writes `data/raw/<date>/` artifacts per ticker: chart png (naked + 90d zoom), datawindow json/csv, news dossier
- Supports single-ticker override (`--ticker AAPL`) and forced re-scrape (`--force`)

**Usage**:
```bash
# Scrape phase for all survivors
python run_swing_research.py 2026-08-22

# Scrape phase for specific ticker
python run_swing_research.py --ticker AAPL

# All S&P 500 constituents (1-year history -> SWING-SPX sheet)
python run_swing_research.py --spx
```

---

## Schwab 1000 Autonomous Screener Engine

**Purpose**: Live two-stage constituent screening across 983 Schwab 1000 (SCHK) stocks for coiled ground-floor bases (long) and ceiling exhaustion (short), scoring via Pine script `rev-screener` indicators, and autonomous dispatch into deep research.

**Entry Point**: `src/screener/schwab_pre_move_scan.py`

**Capabilities**:
- **Stage 1 Fast Filter**: Batch-fetches 983 quotes via Schwab API, filters for liquidity ($15+, 500k+ vol), ATR volatility, distance from 52w high, and earnings blackout exclusions.
- **Stage 2 Technical Coiling & Rejection**:
  - Computes 20 EMA, 50 SMA, 200 SMA, 20d excess return vs SPY, Bollinger %b, Connors RSI-3, and NR7 volatility compression.
  - Classifies **Stan Weinstein Market Stages**: Stage 1 (Base), Stage 2 (Advancing), Stage 3 (Distribution), Stage 4 (Declining), Stage 5 (Recovery).
  - Calculates **Connors Extreme Reversal Zones** (Z0-Z3) with historical 86-91% win-rate edge.
  - Scores setups into **Priority Tiers**: `HIGH_PRIORITY` (score >= 75), `MEDIUM_PRIORITY` (score >= 55), `MONITOR`.
- **Autonomous Dispatch Pipeline** (`--autonomous`):
  - Automatically picks top high-priority setups (capped at `--auto-max 3`).
  - Sequentially runs parallel chart scraping (`run_swing_research.py --ticker <SYM>`), local triage (`run_local_research.py --ticker <SYM>`), deep research (`run_deep_research.py --ticker <SYM>`), and watch alerts synchronization (`run_watch_alerts.py --sync --once`).
  - Registers 24/7 cloud quote alerts with Tastytrade mobile push.
- **Continuous Autonomous Daemon & Slot Engine** (`run_continuous_screener.py`):
  - Continuously loops through the Schwab 1000 universe every `--interval` seconds (default 600s / 10 min).
  - Enriches setups with real-time Tastytrade volatility metrics (IV Rank, IV Percentile, 30d HV, IV-HV spread).
  - **Slot-Aware Deep Research**: Checks local GPU / process slot availability and automatically dispatches exactly **1** top-conviction setup at a time into deep research when the slot is free. If a deep research pass is already running, preserves the slot and holds candidates until it frees up.
  - One-click launch via `scripts\launchers\start_autonomous_scanner.bat`.

**Usage**:
```bash
# Continuous autonomous loop (scans every 10 min, runs 1 deep research in slot when qualified)
python run_continuous_screener.py

# Run with headless scraping
python run_continuous_screener.py --headless

# Single-pass scan, report opportunities, dispatch 1 if slot free, and exit
python run_continuous_screener.py --once

# One-shot manual scan for 10 long basing setups
python src/screener/schwab_pre_move_scan.py --side long --top 10

# One-shot manual scan for 10 prime short exhaustion setups
python src/screener/schwab_pre_move_scan.py --side short --top 10
```

---

## Local Research Agent

**Purpose**: Local-LLM triage, news research, and thesis generation for swing trade candidates (free path — no paid APIs).

**Entry Point**: `run_local_research.py`

**Capabilities**:
- Phase 2C-1: Deterministic prefilter (`src/logic/data_window_filter.py`) — era-robust, exclusion-first triage (PASS / WATCH / CUT); only action code 20 (REVERSAL BUY) is a validated PASS lane
- Phase 2C-2: Qwen enrichment (local LLM + Finnhub + Alpha Vantage + Adanos) — strict GBNF `json_schema` triage verdict; local-first, with remote rescue only on local failure
- Batch Google Sheets update for all ticker decisions
- Phase 2E: Segregate tickers into `data/triage/<date>/_DEEP_RESEARCH` (send_for_deep_research=True, cap applied via `deep_research_sort_key` + `rank_pass_tickers`) or `force/` (manual override)
- Rebuilds `data/<date>/consolidate/consolidated_results.json` ledger from per-ticker `_thesis.json` files (globbing both `out_dir` and the triage folders so reruns stay complete)

**Usage**:
```bash
# Local research for all survivors (after scrape phase)
python run_local_research.py 2026-08-22

# Local research for specific ticker
python run_local_research.py --ticker AAPL

# Force a ticker into deep research regardless of LLM gate
python run_local_research.py --ticker AAPL --force AAPL

# Regenerate all theses (ignore cache)
python run_local_research.py --regenerate
```

---

## Deep Research Agent

**Purpose**: Agentic deep research on tickers flagged by local triage. Runs a multi-pass flow: local bull/bear debate → paid (or local-vision) dual-report synthesis → independent report → senior-PM arbitration. Decomposed into a clean, modular 9-module package under `src/logic/deep_research/`.

**Entry Point**: `run_deep_research.py` (wrapper) / `src/logic/deep_research/pipeline.py:run_deep_research`

**Architecture (`src/logic/deep_research/`)**:
- `pipeline.py`: Central orchestration flow, runner dispatch, and pass lifecycle.
- `artifact_loader.py`: Ingests naked & 90d chart screenshots, datawindow csv/json, and historical dossiers.
- `live_fetcher.py`: Gathers live quotes, real-time news, and options market data.
- `prefetch.py`: Prefetches all remote and local artifacts asynchronously ahead of prompt execution.
- `context_builder.py`: Compiles debate transcripts, flags, technical context, and macro posture.
- `debate.py`: Free local bull/bear agent clash with round-robin rebuttals cached to `<ticker>_debate_v2.json`.
- `pass2.py`: Multimodal synthesis with vision & tool-calling loop (Meta AI / OpenRouter / local Qwen-vision).
- `tv_strategies.py`: Ingests and formats TradingView options strategy finder setups.
- `arbitration.py`: Senior Quantitative PM arbitration cross-examines dual reports and emits binding levels.
- `output_writer.py`: Writes `<ticker>_summary.md`, `_independent.md`, `_arbitration.md`, and Google Sheets sync.

**Capabilities**:
- Processes tickers in `data/triage/<date>/_DEEP_RESEARCH/` (and `force/`), ranked by `rank_pass_tickers`; capped at `DEEP_RESEARCH_CAP` (default 35, rank sets order)
- COST GATE: paid passes run ONLY for tickers the free local triage flagged `send_for_deep_research == true`; an explicit `--ticker` is always run
- **Debate (local, free)**: Bull vs Bear agents + rebuttals on the full data payload (Data Window, live quote, news dossier, fresh/macro news, social sentiment, GEX, engine math, flags, earnings). Cached to `<ticker>_debate_v2.json`.
- **Pass 2 (paid or local-vision)**: full multimodal payload (naked + 90d chart images) with tool calling. Provider: Meta AI (`META_AI_API_KEY`) → OpenRouter (`OPENROUTER_MODEL`, default `minimax/minimax-m3`) → fallback to local GPU (Qwen3.8-27B + mmproj vision).
- **Pass 2-IND**: independent macro & technical thesis (separate gem: `independent_gem.md`)
- **Pass 2-JUDGE**: local senior-PM Ponytail arbitration cross-examines both reports → final binding directive; appended to both reports
- Writes per ticker: `<ticker>_gemini_thesis.md`, `_deep_context.json`, `reports/<date>/<ticker>_summary.md` (+ `_independent.md`, `_arbitration.md`), updates the Google Sheet verdict, and runs the local thesis-drift consistency check vs the prior thesis
- `--local` forces 100% local inference (no remote API calls)

**Usage**:
```bash
# Run deep research on today's triage folder
python run_deep_research.py 2026-08-22

# Single ticker (auto-scrapes + local-researches first if no artifacts exist)
python run_deep_research.py --ticker META

# Force tickers through local research first, then deep research
python run_deep_research.py --force META,AMD

# 100% local (no paid calls)
python run_deep_research.py 2026-08-22 --local
```

---

## Watchlist & Trigger Alert Engine

**Purpose**: Keep track of generated research reports, extract structured tactical levels (Entry Zone, Stop Loss, Targets, Options structures, Invalidation rules), poll live prices, and dispatch real-time trigger alerts to console, SQLite, and Google Sheets.

**Entry Point**: `run_watch_alerts.py`

**Capabilities**:
- **Report Level Extractor** (`src/logic/report_level_extractor.py`): Ingests markdown reports (`_summary.md` + `_arbitration.md`) and extracts structured levels via embedded `json:watch_levels` block or deterministic regex fallback to `<ticker>_watch_levels.json`.
- **Universal Level Engine** (`src/tracking/level_engine.py`): STALK is not a decision — it means the levels are armed. Every armed level (entry zone low/top, breakout level, prior 20-day high from live Data Window or daily bars, T1/T2, tactical stop, invalidation) is evaluated as a cross event when price trades through it intraday. Crosses require RVOL >= 1.0x the 20-day average daily volume (an unavailable ADV20 leaves the cross tagged UNMEASURED, never dropped). One alert per (ticker, level, day) plus a `LEVEL_ALERT_COOLDOWN_MIN` in-process cooldown; trigger/resistance levels re-arm after a close back through (the poll price is the close proxy), STOP/INVALIDATION are single-fire per day. Coverage arms every name, not a subset: active watch_targets UNION dossiers from the last 21 sessions (dossier `long_plan` levels, placeholders excluded). A demoted trigger is never zeroed: the BREAKOUT re-arms from the recorded demotion reason, and the plan gate rebuilds T1/T2 above it (next resistance or ATR multiple, tagged `targets_rebuilt`).
- **Prior Plan Outcome** (`src/tracking/plan_outcome.py`): for a ticker's stored plan, loads the levels / entry mode / plan date, pulls daily and intraday highs/lows since that date, and computes per level: crossed or not, when (daily date + latest-session intraday timestamp), and whether it held on close. Outcomes: `broke_and_holding`, `failed_breakout_closed_back_below`, `broke_and_pulled_back_retest_entry`, `not_triggered`, `target_reached`, `stopped_stop_crossed`, `invalidated` — then the position judged at the live price (in zone / running / stopped, R:R at market to T1 and T2, RUNNING_ACTIONABLE vs RUNNING_NO_ROOM). Injected as the "PRIOR PLAN OUTCOME" block into the deep-research pass-2 and judge prompts, the mid/local triage prompt, and the chat context, and exposed to the chat as the `get_prior_plan_outcome` tool. The chat must never say a level did or did not trigger from the spot price alone.
- **Printed Verdict From The Engine** (`run_watch_alerts.py` `_engine_verdict` / `_verdict_line`): the console line, the per-cycle log and the `--once` print carry the level engine's and the gate's verdict — outcome, R:R at market, the lane's MEASURED/UNMEASURED tag, and the armed level count (STALK is only a label for armed levels; a STALK with no armed level is labelled UNARMED and is rejected at write time in both the sync and judge paths via `level_engine.has_armed_level`). The judge's conviction never prints as the verdict.
- **Dropped-Breakout Repair** (`src/tracking/plan_repair.py`): a one-time sweep that rebuilds and re-arms plans already stored with a dropped or broken breakout — the trigger is restored from its recorded demotion reason (never zeroed) and T1/T2 are rebuilt strictly above it, tagged `targets_rebuilt` with the basis (next resistance → ATR multiple → plan risk). A trigger not recoverable from a real number is skipped, never invented; closed/invalidated history rows are skipped. The same repair runs on plan read (`restore_demoted_trigger` arms the trigger from the recorded reason). `--reconcile-rows` (opt-in) additionally makes the stored plan of record win where an active `watch_targets` row carries a different trigger — the live GOOGL case: the plan's trigger is **356.83** (the arbitration directive), while 355.00 in the row is the options put wall the regex extractor picked up. `python run_watch_alerts.py --repair-breakouts` (add `--repair-dry-run`, `--reconcile-rows`) or `python -m src.tracking.plan_repair --write`.
- **At-Market Re-Score** (`run_watch_alerts.py` `_rescore_at_market` / `_apply_running_rescore`): on any level cross, or whenever price is above the zone top and below T1, the plan is re-scored at the live price with the live Data Window (R:R reuses `zone_arrival_evaluator`'s math and the single `is_actionable` gate). `RUNNING_ACTIONABLE` (gate clears, stop a real level below price, R:R at market >= floor) goes IN_TRADE with the "BUY 100 {T} at market-$X | stop | T1 | R:R@mkt" push; `RUNNING_NO_ROOM` stays armed. A target reached WITHOUT a fill is never terminal: `TARGET_HIT_NO_FILL` plus a forced re-queue into local triage on the live bar (B3). `MISSED_RUNAWAY` is not terminal anymore — legacy rows re-arm through this path.
- **Plan Geometry Gate** (`src/logic/level_validation.py:check_breakout_geometry`): any plan carrying `breakout_level > 0` must have targets above the trigger and R:R at the trigger above floor (the META case: T1 742.09 with trigger 747.60). A broken trigger is demoted (stripped) so the limit-zone path survives; only a pure-breakout plan then fails with no entry left. Arbitration applies it to the judge output before persisting and the judge prompt states the rule.
- **Runaway Replay Corpus** (`scripts/research/replay_runaway_rules.py`): replays each missed move under `zone_top_market` / `high_20d_break` (RVOL ≥ 1.0) / `post_t1_reentry` (refreshed stop) through `evaluate_setup_lifecycle_bars` (next-open entry, stop-first ambiguity, 21-bar walk) with the frozen `suggestion_scorer` cost model, so every R is NET. In-sample corpus ends 2026-08-21; the forward log decides out-of-sample. Reports per rule: era split (2006-2015 vs 2016-2026), first/second halves, ticker breadth, median R, and fire-rate (must stay under 6% of bars). `--write-labels` emits `data/research/rule_labels.json`, and each alert's MEASURED/UNMEASURED tag plus its "actionable" vs watch-only wording come from that file — fail-closed to watch-only until a rule passes (n ≥ 20 resolved fills, > 45% win rate, positive expectancy, fire-rate under 6%). The three named fixtures (META/VST/NRG) land under `data/replay/runaway_fixtures.json`, each either alerting at its cross with a stated R:R at market or documented as a no-trigger with its reason (a fixture with no stored plan is never replayed against invented levels). The runaway lane is also forward-logged as `RUNAWAY_AT_MARKET` in `forward_log.py` (200-observation floor) whenever its gate fires, so an UNMEASURED lane can still graduate.
- **Conviction Is a Label** (no ranking key): cards, alerts and the copilot show gate result -> R:R at market -> lane -> MEASURED/UNMEASURED, with conviction only a trailing label. Watch ordering drops `conviction DESC`, `action_engine`'s high-conviction count is display-only, and every write path caps conviction to the band its own verdict supports (`alert_evaluator.cap_conviction`).
- **Armed Levels in the API**: `/api/watch-targets` exposes each row's armed level set (`armed_levels` / `armed_kinds`: ZONE_LOW, ZONE_TOP, BREAKOUT, HIGH_20D, T1, T2, STOP, INVALIDATION), so a stored plan whose trigger was demoted still shows its armed BREAKOUT.
- **SQLite Watch Database** (`src/tracking/watch_manager.py` -> `data/research_watch.db`): Stores active watch targets, live price tracking, distance to entry %, and alert audit logs.
- **Tastytrade Cloud Alerts Integration** (`src/clients/tastytrade_client.py`): Automatically registers 24/7 cloud quote alerts (`POST /quote-alerts`) on Tastytrade's cloud servers (Entry Zone, Stop Loss, Targets 1 & 2), triggering instant mobile push notifications and SMS to the **Tastytrade Mobile App** on your phone with zero local machine runtime.
- **Google Sheets Mirror**: Synchronizes live watch targets, distance %, and status badges (`🎯 IN ZONE`, `⏳ STALKING`, `🛑 INVALIDATED`, `🏁 TARGET HIT`) to the dedicated **`WATCH-TRIGGERS`** tab in the Trades spreadsheet.
- **Trigger Alert Daemon**: Polls real-time prices (Alpaca / Yahoo) every interval and dispatches deduplicated alerts on state transitions (`STALKING` -> `IN_ZONE` -> `TARGET_HIT` / `STOP_BREACHED`).

**Usage**:
```bash
# Sync/index reports into SQLite, Google Sheets & register Tastytrade cloud alerts
python run_watch_alerts.py --sync --once

# Continuous live price polling & alert loop during market hours
python run_watch_alerts.py --loop --interval 60

# Re-index reports for a specific date
python run_watch_alerts.py --sync --date 2026-08-29
```

---

## Position State & Monitor

**Purpose**: Single source of truth for OPEN positions, with a live polling loop that re-evaluates each open trade against live quotes.

**Entry Point**: `main.py` (started by `run_market_orchestrator.py`)

**Capabilities**:
- `data/positions.json` is the authoritative record (ticker, side, entry, stop, target, last eval)
- ENTRY alert → opens a position + spawns a per-ticker monitor thread
- EXIT alert (TradingView) → routes through the **Institutional Exit Veto Engine** (`skills/exit_management_and_veto.md`):
  - **Tier 1 (Scale Trim / Target Hit)**: Automatically locks profit on 50% at Target 1 ($R \ge 1.5$) and ratchets remaining stop to Break-Even + max($0.05, 0.1×ATR) buffer (Golden Lock rule: never turn a winning trade into a loss). Closes remainder at Target 2.
  - **Tier 2 (Catastrophic Circuit Breaker)**: Mandatory market exit if drawdown reaches $\ge 1.25\times$ 5m ATR or 30% option premium loss.
  - **Tier 3 (Technical Invalidation vs Wick Tap)**: Vetoes false exits if price wicks through invalidation but candle closes structurally intact above VWAP/POC. Confirms exit if 5m candle closes beyond line on volume.
  - **Tier 4 (Midday Chop Stagnation Kill)**: Scratches stagnant positions open $\ge 35$ minutes between 11:15 MT and 12:45 MT without Target 1 to prevent theta bleed.
  - **Tier 5 (EOD Mandatory Flatten)**: Flattens all 0DTE and intraday scalps before 13:45 MT (3:45 PM ET).
- **Execution Validator & Bar-Based Fill Simulator** (`src/tracking/execution_validator.py`):
  - Deterministic evaluation of trade setups via pure chronological bar-walking (`evaluate_setup_lifecycle_bars`).
  - Audits exact limit fills, breakout triggers, gap-through-stop at open pricing, and stop-first conservative ambiguity resolution.
  - Supports RSI2 opening-ceiling validation, maximum holding period time exits, and episode index tracking across setup lifecycles.
  - `close_only_stop=True` exit pricing (long, mirrored for short): intraday breach of `catastrophic_r` (anchored to `initial_risk`, so it stays active after `scale_at_r` moves `stop_loss` to breakeven) exits at `min(open, cat_stop)` (`max` for short); otherwise a close through `stop_loss` exits at `close`; an open beyond `stop_loss` that stays inside `cat_stop` and recovers by close is not an exit.
  - `scale_at_r` trades return `r_scaled` (blended realized R against `initial_risk`) and transition `STOP_BREACHED` / `STOPPED` to `COMPLETED` when `r_scaled >= 0.1` (breakeven/below stays `STOP_BREACHED`).
- **Durable Alert Outbox & Schema v2 Event Accounting** (`src/tracking/alert_db.py`, `src/tracking/position_state.py`):
  - Schema v2 with `schema_meta` migration and immutable `trade_events` audit trail.
  - Quantity-aware position accounting (`remaining_quantity`, scale-outs, fee and slippage tracking).
  - Durable alert routing stages (`RECEIVED` -> `ROUTED` -> `COMPLETED`) with startup outbox replay to prevent dropped alerts.
- Each monitor polls live quotes every `POSITION_POLL_INTERVAL` sec, hard-checks stop/target deterministically (no LLM); the local LLM only writes a playbook/commentary string
- On tracker restart, monitors are rehydrated from `data/positions.json`

**Files**:
- `src/tracking/position_state.py` — atomic load/save/upsert/close of `data/positions.json` with quantity-aware scaling
- `src/tracking/alert_db.py` — SQLite database with Schema v2, immutable `trade_events`, and durable routing outbox
- `src/tracking/position_monitor.py` — `PositionManager` (queue router) + `PositionMonitor` (per-ticker thread)
- `src/tracking/execution_validator.py` — chronological OHLC execution verification & lifecycle fill simulation
- `src/tracking/alert_evaluator.py` — real-time local LLM triage & exit veto decision engine
- `src/tracking/sheets_tracker.py` — Google Sheets mirror (Alerts, Trades, SWING-SPX sheets)

**Fill at open & live R (Oct 2026)**:
- An intraday entry fills at the live execution quote at open, not the TradingView alert level (`position_monitor._resolve_fill`). The alert level is kept as `alert_price` (position) / `entry_px` (`intraday_signals`); the fill is `entry_price` / `your_fill`, with `fill_source` (`quote` | `alert`) and `fill_latency_s`.
- If the quote is already at or through the plan stop, no position is opened: the signal is logged `taken=0`, `llm_verdict='GATE:no_fill'`, with the reason.
- The taken `intraday_signals` row is written before the monitor thread starts, so a first-poll close still records its realized `exit_r`. `exit_r` is the account's realized R only: it is never copied from `pine_exit_r`, and an upsert never overwrites it. ENTRY payloads no longer write `pine_exit_r` (Pine zero-fills `exit_r` on them).
- `/api/scoreboard` → `intraday.live` and `skills/postmortem_live.md` §1b report live R next to Pine R on the same taken trades (gap, fill slippage in R, no-fill count), from `INTRADAY_LIVE_RECORD_START`. The signal tables still grade Pine exits.
- One-time history repair: `python scripts/repair_intraday_exit_r.py` (dry run) / `--write` (backs up to `data/backups/` first).

**Layered entry for research plans (Oct 28 2026)** (`src/logic/layered_entry.py`):
- Every LONG deep-research plan carries `shares_plan.layers`: when R:R at market >= 1.5 and no earnings inside `order_ticket.EARNINGS_BLOCK_DAYS`, 1/3 BUY NOW (marketable, cap spot + 0.1 ATR) + 1/3 at zone top + 1/3 at zone low; otherwise limits only (zone top / mid / low). Equal shares per tranche, sized so the risk if ALL fill = `trade_rules.DEFAULT_RISK_BUDGET_USD`, so averaging down never adds risk. Unfilled tranches cancel on a daily close below the stop or when T1 prints.
- Why: one resting limit 7-62c under spot never filled on RKLB/ON/EBAY/HST, which then ran 10-16%. Replay on 203 research plans: R:R@mkt >= 1.5 (n=67) layered +0.41R mean / +0.15R median, always a fill; single limit +0.39R / +0.00R, 15% never fill; all at market +0.23R. Below 1.5 a starter did not help. n=67 is small: lane `LAYERED_ENTRY` is UNMEASURED and forward-logged (`src/tracking/forward_log.py`) when a starter plan is actionable.
- The arbitration report gets a "🪜 Layered entry" table (display only when the level gate rejected the plan); the order ticket becomes `order_type: LAYERED` with `qty` = total shares and `risk_usd` = risk if all fill.
- Held names: `data/position_targets.json` (e.g. `{"GOOGL": 200}`) sets a target position. `src/tracking/position_targets.held_shares` sums synced Schwab EQUITY rows across accounts; `layered_entry.cap_layers_to_position` sizes the layers to the gap (top tranche first) and shows `AT_TARGET` / "no adds" at or above it. Held with no target: plan unchanged, holding stated.
- The layered line is in the binding-levels header at the top of BOTH `_summary.md` and `_arbitration.md` (`report_consistency.binding_block`), including gate-rejected plans (that early return used to skip the header), on the desk opportunity card (`layers_line`) and on the Tickets tab.
- Nightly research scorecard (`src/tracking/research_scorecard.py`, backend job `scorecard` after `counterfactual`): every judge/rule LONG plan since 2026-08-01 (gate PASS and REJECTED) scored on daily bars — hold from the research spot vs SPY at 5/10/21 bars; plan stop/T1 R for market (next open), single limit at zone top (10 sessions), and layered entry; bucketed by gate, source, lane, layer mode and `run_bucket` (stock minus SPY over the 10 bars before research: RAN >= +5%, FELL <= -5%). Table `research_scorecard`; report on `/api/notifications/trust` → `components.research_scorecard`; CLI `python -m src.tracking.research_scorecard [--report]`. Measurement only. Cells read only at n >= 30.
- Stop repair (`order_ticket.repair_long_shares_plan`) measures the 0.7 ATR stop floor from the zone LOW, the same fill the level gate uses. It used the zone top, so a stop passed repair and failed the gate (GOOGL 2026-10-29: 260.30 kept, gate wanted <= 258.17).

**Config**:
- `POSITION_POLL_INTERVAL` (default 60) — seconds between quote polls per open position
- `INTRADAY_FILL_FROM_QUOTE` (default 1) — `0` restores the alert-level entry
- `INTRADAY_LIVE_RECORD_START` (default `2026-10-02`) — first date of the live R record; earlier `intraday_signals` rows include pytest fixtures written before `tests/conftest.py` isolated the DB

---

## LLM Server

**Purpose**: Local GPU LLM inference via `llama-cpp-server` (llama-server.exe), OpenAI-compatible API on port 8000.

**Profiles** (all in `scripts/launchers/`):
- `start_llm_server.bat` — Qwen3.5-9B-Q8_0, `-c 32768`, `--parallel 3` (~10923 ctx/slot). The tracker/triage default.
- `start_llm_server_markewt_orch.bat` — Qwen3.5-9B, `-c 130000`, `--parallel 1` (single 130k slot; for very large deep-research payloads; serializes concurrency)
- `start_llm_server_qwen38_27b_q6.bat` / `_q4_uncensored.bat` / `_q3_mtp.bat` — Qwen3.8-27B UD-Q6_K / UD-Q4_K / Q3_K_M + `--mmproj` vision projector, full `-c 262144` (256k slot), `-b 2048 -ub 2048`, `--split-mode row`, `-ctk q4_0 -ctv q4_0` (fits inside 32GB dual GPU VRAM with ~8.5GB headroom; high-throughput 30k+ token prompt ingestion). Used for local vision deep research.

- `start_llm_server_inkling_mini.bat` — Inkling-2-Mini UD-Q4_K_XL + mmproj + DSpark draft (`llama-cpp-server-unsloth`, build b12588), `-c 524288 --parallel 3 -kvu -fa on -ctk q4_0 -ctv q4_0 -b 128 -ub 128 --split-mode layer -ts 47,53` with CUDA graphs ON; aliases `inkling,inkling-mini,gpt-4,qwen`. **512k unified context = 174,762 min per slot, 524,288 for a single job** (prefill ~700 tok/s, decode ~31 tok/s), sized for **2 deep research + 1 local triage in parallel** (`LLM_SLOTS=3`, `MAX_CONCURRENT_FULL=2`, `MID=1`, `LOCAL=2`, `MAX_CONCURRENT_DEEP=3`). VRAM ≈ 28.0/32.6GB (~4GB free). **The launcher now uses `llama-cpp-server-b12631` + `models/Inkling-2-Mini-UD-IQ4_XS.gguf`, not the old b12588/Q4_K_XL pair** — IQ4_XS uses the collapsed `inkling2_loop` layout (24 layers + `loop.count=3`) which b12588 cannot load, while b12631 also slashes the pp compute buffer from 8.2GB to 2.2GB/GPU. 640k OOMs by 13MiB; 1M needs graphs off. The `b12631` bundle also ships without `cudart/cublas` DLLs, so the launcher copies them into it as well. **That bundle ships `ggml-cuda.dll` without `cudart64_12.dll`/`cublas64_12.dll`/`cublasLt64_12.dll`, so the CUDA backend silently fails to load and the model runs 100% on system RAM (18.5GB RSS, GPUs idle, no error).** The launcher now copies the three DLLs from `llama-cpp-server-b12608` and aborts if `--list-devices` shows no `CUDA0`. `llama-server.exe --list-devices` is the 1-second check: `(none)` means CPU-only. **Reasoning gotcha:** Inkling's chat template reads `reasoning_effort` (default **0.9**) and ignores `enable_thinking`, so without `--reasoning-effort none` the model spends the whole `max_tokens` budget in `reasoning_content` and returns empty `content` (`finish_reason='length'` at 0 chars) → `API returned empty content` → news sentiment falls back to lexicon scoring. `--reasoning off` alone is cosmetic; `--reasoning-budget 0` is broken with this model (it loops on raw `<|content_thinking|>` control tokens). Effort 0 still emits ~180 thinking tokens, so `max_tokens` must exceed that (2048+ is fine, 16 is not). `llm_client` now forwards `disable_thinking=True` → `reasoning_effort: none` and `reasoning_effort=` → the template's effort, so mechanical calls (sentiment/triage/pass2/debate agents) stay at 0 while the judge/writer get `JUDGE_REASONING` (default `high`, with 4k/24k budgets to absorb the thinking).

- `start_llm_server_muse_glimmer.bat` — Muse Glimmer 1.5 30B UD-Q3_K_XL (Unsloth, 14.1GB) + mmproj-Q4_K_M + DFlash2 draft, `llama-cpp-server-b13526` (needs ≥ b13526-ish for 1.5; b12973 untested), `--spec-type draft-dflash --spec-draft-n-max 15`, `-c 1048576 --parallel 8 -kvu` (131k ctx/slot for 100k+ deep-research prompts), `-fa on -ctk q8_0 -ctv q8_0 -ngl 999 --split-mode layer` (~27GB VRAM est). Measured: ~20GB VRAM total (10.2+9.4GB), ~76 t/s decode w/ DFlash (~10-17% draft acceptance), prefill ~224 t/s. **Requires ffmpeg+ffprobe on PATH for vision** — bundled at `tools/ffmpeg/ffmpeg-9.1-essentials_build/bin` (launcher prepends it). **Reasoning gotcha:** template uses `reasoning_effort` (low/medium/high/xhigh, server default `high` via `--reasoning-effort high`), ignores Qwen's `enable_thinking`; `llm_client.py` auto-detects Glimmer via `/v1/models` aliases (`_probe_local_is_glimmer`) and sends `chat_template_kwargs.reasoning_effort` (`low` when `disable_thinking`, override via `LOCAL_LLM_IS_GLIMMER=1` env or `reasoning_effort` arg). Benchmarks vs Qwen4-35B-A3B: wins ~12/14 categories (DeepSWE 74.1 vs 63.0, Terminal-Bench 34.9 vs 21.2, AA-index 34 vs 25) and uses ~3x fewer output tokens.

**Common flags**: `--host 127.0.0.1 --port 8000 -fa on -ctk q8_0 -ctv q8_0 -ngl 999 --reasoning off --jinja`. `--reasoning off` is required so clean JSON + GBNF `json_schema` response formats work (no thinking trace to conflict).

**Sync rule**: `LLM_LOCAL_CONCURRENCY` in `.env` MUST match the server's `--parallel` flag, and per-slot context (`-c / --parallel`) must exceed the largest prompt (~6.2k triage, ~8.6k deep-research).

**Lifecycle**: Managed by `run_market_orchestrator.py` (auto-start/stop/healthcheck); any externally-managed server on port 8000 is adopted instead of started.

---

## LLM Clients

**Purpose**: Python wrapper clients for LLM inference across backends, with a native tool-calling loop.

**Files**: `src/clients/llm_client.py`

**Capabilities**:
- `query_local_llm()` — single entry point; provider priority: Meta AI (`META_AI_API_KEY`) → OpenRouter (`OPENROUTER_KEY`/`OPENROUTER_MODEL`) → local llama-server (local-first when `use_openrouter=False`)
- Vision: `image_paths` (base64 PNG, resized to 640px) for multimodal chart analysis
- Structured output: `json_schema` (GBNF-compiled on the local server) and `json_mode`
- Local concurrency throttled by `LLM_LOCAL_CONCURRENCY` semaphore
- **Multimodal requests are serialized across processes** (`_local_vision_lock`, OS file lock in `%TEMP%/devin_llm_vision.lock`, `LLM_VISION_SERIAL=1` default): two image requests in flight at once killed llama-server on 2026-11-23 (vision encoder OOM), and the in-process `_LOCAL_GPU_LOCK` cannot see the other research-queue workers. Text-only requests still use every `--parallel` slot. The lock is re-entrant per thread and is released by the OS if the holder dies.
- **A dead local server raises `LocalLLMUnreachableError`** (with a console banner) instead of returning `""`; `""` is reserved for real generation failures. Deep research and local research call `assert_local_llm_ready()` before any ticker work, re-raise out of the per-ticker loop, and deep research refuses to write a contract report when Model A is empty — a down GPU server must never produce a thesis.
- `assert_local_llm_ready()` distinguishes **booting from dead**: a llama-server process with no listening port yet (`local_llm_status() == "starting"`) is waited on up to `LLM_STARTUP_WAIT_SEC` (default 600s) and the UI banner shows an amber "LOCAL LLM STARTING"; with no process at all it fails immediately. `/api/status` now returns `llm_status` (`online`/`starting`/`offline`) alongside `llm_online`.
- **Tool-calling loop** (`use_tools=True`) with these tools: `fetch_earnings_calendar`, `search_web` (Brave+DDG+Parallel), `fetch_finnhub_news`, `fetch_alpaca_news`, `get_realtime_quote`, `fetch_options_chain`, `scrape_tradingview_options_finder` (TV Strategy Finder + volume charts), `fetch_historical_zone_and_regime_analytics`, `fetch_tastytrade_volatility_and_options` (IV Rank, HV/IV spread, option liquidity rating, short borrow rate), `run_quantitative_plugin`, `get_candles` (`src/tracking/candle_service.py` — deterministic daily/5m/1m candles from Schwab, `get_intraday_candles` for the intraday series, day high/low/close, first-touch time and hold-on-close per named level, and R:R at market from the stored plan; the chat prompt mandates it for every level question and forbids answer from the spot price alone), `execute_python_code` (sandboxed: pre-loaded `df`/`df_intraday`/`dw` with a 5-second timeout; only reachable through the explicitly approved `/api/copilot/execute-python` endpoint), `fetch_prior_research`, `detect_candlestick_patterns`

---

## Analytics Plugins

**Purpose**: Decoupled quantitative analytics plugins that enrich Data Window snapshots and are callable by the LLM via the `run_quantitative_plugin` tool.

**Files**: `src/plugins/`

| Plugin | File |
|---|---|
| Order Flow (volume accumulation, CMF, VP liquidity nodes) | `order_flow_plugin.py` |
| Earnings History | `earnings_history_plugin.py` |
| Squeeze Expansion | `squeeze_expansion_plugin.py` |
| HTF Confluence | `htf_confluence_plugin.py` |
| Candlestick Patterns (pin bars, shooting stars, gap fill retests, inside days, engulfing) | `candlestick_patterns_plugin.py` |
| Tastytrade Volatility (IV Rank, IV Percentile, 30d/60d/90d HV, IV-HV spread, liquidity stars, borrow rate) | `tastytrade_plugin.py` |
| Schwab Portfolio & Flow (live positions, cost basis, unrealized P/L, institutional options sweeps) | `schwab_plugin.py` |

**Registry**: `plugin_manager.py` — `PluginManager.run_all(ticker, df, dw)` / `enrich_datawindow_with_plugins()`.

---

## Data Clients

**Purpose**: External data source integrations.

**Files** (`src/clients/`):
- `gmail_client.py` — Gmail IMAP (TradingView alert emails)
- `price_client.py` — Real-time price quotes (multiple exchanges)
- `news_client.py` — Alpaca/Finnhub news headlines
- `news_researcher.py` — Multi-pass local-LLM news synthesis (free)
- `search_client.py` — Web search via DuckDuckGo / Brave
- `google_grounding_client.py` — Google Grounding (Gemini + web search)
- `finnhub_client.py` — Finnhub API (macro, earnings)
- `alphavantage_client.py` — Alpha Vantage (technical data)
- `earnings_client.py` — Earnings data
- `macro_client.py` — Macro context builder
- `options_client.py` — Live options chains (Alpaca snapshot, yfinance fallback) + quote tools for the deep-research LLM
- `schwab_client.py` — Schwab API (unusual options flow scan); first-time auth via `setup_schwab.py`
- `kalshi_client.py` — Kalshi prediction markets (RSA-signed requests; key at `kalshi/tradingview.txt`)

---

## Data Layer

**Purpose**: Fetch and normalize market data.

**Files** (`src/data/`):
- `tv_scraper.py` — TradingView chart scraper (Playwright + Chrome profile): naked + 90d zoom screenshots, Data Window JSON/CSV (300 daily bars × ~85 indicator columns)
- `tv_options_scraper.py` — TradingView Options Suite: Strategy Finder (spreads with max P/L, R:R, breakevens) → `{symbol}_tv_strategies.json` + volume heatmap/expiration/strike screenshots
- `csv_adapter.py` — CSV integrity checks + Data Window snapshot conversion, trailing 10d volatility/return
- `artifact_cache.py` — TTL-based artifact cache under `data/artifacts/<date>/<ticker>/` (quotes, news, options, debate transcripts)
- `backfill_news.py` — Backfill news for historical dates
- `import_all_history.py` — Import all historical TradingView alerts from Gmail

**Commands**:
```bash
# Backfill news data for historical dates
python src/data/backfill_news.py --date 2026-07-09

# Import all historical TradingView alerts from Gmail
python src/data/import_all_history.py
```

---

## Deterministic Logic

**Purpose**: The exclusion-first math layer. The deterministic filter owns the trading verdict; the LLM never overrides it.

**Files** (`src/logic/`):
- `data_window_filter.py` — Revanth Data Window pre-filter: parses the TV scrape, decodes action codes/masks, emits PASS/WATCH/CUT + long & short trade plans; `deep_research_sort_key` / `rank_pass_tickers` rank candidates
- `trigger_gaps.py` — Buy-trigger gap engine: deterministic distance-to-buy per gate (feature flag `TRIGGERS_ENABLED`)
- `scenario_model.py` — One-step scenario projection (zone/stop/target per candidate price)
- `watch_ranker.py` — Ordering hook for the `rank_model_score` field; the learned LightGBM path was removed, so `score_data_window()` returns None and callers fall back to deterministic ordering
- `response_model.py` — Historical state-response lookup (edge vs baseline buckets)
- `buy_precedent.py` — Last Code-20 (REVERSAL BUY) performance for a ticker
- `strike_validator.py` — Deterministic option-structure geometry validation (kills naked-leg/ITM-credit rationalizations)
- `thesis_drift.py` — Local-only consistency check between today's thesis and the prior one (contradictions vs expected setup changes)
- `deterministic_cascade.py` — Survivor list builder (screener → cascade → sheet rows)
- `process_survivor.py` — Per-ticker scrape task + local triage task (`prefilter_ticker`, `generate_thesis_task`)
- `alert_parser.py` — TradingView alert email → structured dict
- `deep_research.py` — Deep research pipeline (see Deep Research Agent)

---

## ML Models & Training

**Purpose**: Offline trained models used by the deterministic layer.

**Artifacts**: `data/models/` (`state_response.json`)

**Commands** (`scripts/ml/`):
```bash
# Build the state-response model buckets
python scripts/ml/build_state_response.py
```

---

## Attribution Agent

**Purpose**: Build attribution datasets and analyze trade performance.

**Entry Point**: `scripts/attribution/`

**Commands**:
```bash
# Build attribution dataset
python scripts/attribution/build_dataset.py

# Run attribution analysis
python scripts/attribution/attribution.py
```

---

## Model Setup Agent

**Purpose**: Download and set up LLM models for local inference.

**Entry Point**: `scripts/dev/`, `scripts/llm_setup/`

**Commands**:
```bash
# Download Qwen3.8-27B GGUF + mmproj vision projector (hf-transfer)
python scripts/dev/download_qwen38.py

# Download latest Qwen
python scripts/dev/download_latest_qwen.py

# Download any model by name
python scripts/llm_setup/download_model.py --model-name "model-name"

# Generate finetune dataset
python scripts/llm_setup/generate_finetune_data.py
```

Models land in `models/`; vision deep research requires the matching `mmproj-*.gguf` projector.

---

## Report Evaluation

**Purpose**: Score deep-research reports against fixtures across 4 buckets: (A) Data Window literal transcription, (B) deterministic decode/derivation, (C) measured-claim attribution/citations, (D) posture agreement with the deterministic verdict.

**Commands** (`scripts/eval/`):
```bash
python scripts/eval/score_reports.py
python scripts/eval/validate_report.py
```

---

## Triage Utilities

**Purpose**: Re-triage and watch-trigger tooling on persisted artifacts.

**Commands** (`scripts/triage/`):
```bash
# Re-run data window filter over existing artifacts
python scripts/triage/retriage_datawindows.py

# Validate trigger-gap computation
python scripts/triage/validate_trigger_gaps.py

# Print open buy triggers for a date
python scripts/triage/watch_triggers.py 2026-08-22
```

---

## Stock Trading Cockpit & Copilot WebUI

**Purpose**: Modern, unified full-stack trading operations cockpit and interactive AI Copilot (`run_ui.py`). Modular FastAPI backend mounted under `src/ui/` with real-time SSE streaming, asynchronous research execution queues, background process supervision, and dynamic charts.

**Entry Point**: `run_ui.py` (server launcher) / `src/ui/app.py:create_app`

**Architecture (`src/ui/`)**:
- `app.py`: Central FastAPI factory, CORS & Cache-Control headers, static mounts (`web/`).
- `routes/alerts.py`: TradingView alerts history, Gmail 1-shot ingestor triggers, local triage verdicts.
- `routes/copilot.py`: REV CHAT interactive copilot, SSE token streaming, sandbox Python execution (`/api/copilot/execute-python`), session persistence in SQLite. The deep research page (`web/research.html`) auto-restores the latest per-ticker chat session on load and its copilot header has a 🕘 Chats browser (15-day per-ticker session list, select to continue a prior thread, 🗑️ to delete) plus ✚ New for a fresh session; continuation works because the client reuses the stored `session_id` so new turns append to the same thread.
- `routes/intraday.py`: Open position state, live P&L streaming, emergency flatten commands, 0DTE trade simulator.
- `routes/portfolio.py`: Live Schwab brokerage holdings, positions, balances, day P&L.
- `routes/research.py`: Dossier viewing, multi-pass report tabs (`_summary.md`, `_independent.md`, `_arbitration.md`), chart image streaming, async research queue dispatch.
- `routes/screener.py`: Live Schwab 1000 constituent scanner trigger, autonomous continuous screener status, filter overrides.
- `routes/status.py`: Process supervisor status, port diagnostics, live system log streaming.
- `routes/trades.py`: Daily survivor cascade rows, action codes, and trade plans.
- `routes/watchlist.py`: Research watch targets, trigger alert rules, distance-to-entry tracking, and Tastytrade cloud alert registration.
- `services/copilot_context.py`: Multi-modal market context compiler (ingests live Schwab holdings, 90d options sweeps, Tastytrade IV metrics, datawindows, reports, and real-time quotes).
- `services/daemon_manager.py`: Start/stop/inspect lifecycle supervisor for background daemons (`main.py`, `continuous_screener`).
- `services/research_queue.py`: Multi-slot research task queue manager with process/thread isolation and database rehydration.
- `state.py`: SQLite schema migrations (`data/research_watch.db`), process maps, and shared runtime buffers.

**Usage**:
```bash
# Launch Cockpit UI on port 8080 with auto-browser launch
python run_ui.py

# Launch on custom port
python run_ui.py --port 8080 --no-browser
```

---

## Quantitative Strategy Skills & Risk Playbooks

**Purpose**: Systematic institutional knowledge base and quantitative playbooks loaded into local LLMs (`src/tracking/alert_evaluator.py`, `gems/revanth-gem-local.md`, `gems/revanth-0dte.md`).

**Files** (`skills/`):
- `exit_management_and_veto.md`: 5-Tier institutional exit hierarchy (Target 1 scale trim 50% + BE+ lock, catastrophic ATR loss cap, technical invalidation vs wick tap, midday chop stagnation kill, EOD mandatory flatten).
- `execution_timing_gates.md`: Time-of-day execution permissions and blackouts (Midday lull gate 11:15-12:45 MT, Power Hour index trend acceleration exception for QQQ/SPY, 15m opening range filter).
- `catastrophe_risk_controls.md`: Capital protection circuit breakers, maximum $1.25\times$ 5m ATR stop distance, 3 consecutive intraday loss day pause, slippage limits.
- `weinstein_stage_rules.md`: Stan Weinstein 4-Stage cycle classification (Stage 1 Base, Stage 2 Markup, Stage 3 Distribution, Stage 4 Markdown, Stage 5 Recovery) and multi-timeframe moving average confluence (20 EMA, 50 SMA, 200 SMA).
- `options_spread_architect.md`: Structure selection mapped to Tastytrade IV Rank (<30 Long Debit/Singles, 30-50 Defined-Risk Spreads, >50 Credit Spreads/Short Financing), Expected Move (EM) bounds, and strike delta selection.
- `postmortem_learnings.md`: Empirical session audit findings (vetoed Grade A entries: -0.030 R, n=74; lunch lull failure clustering analysis, index power hour exceptions).

---

## Utility Scripts

### Email Inspector
```bash
python scripts/mail/inspect_emails.py
```
Inspect raw TradingView alert emails in Gmail.

### Test LLM Call
```bash
python scripts/llm_setup/test_llm_call.py
```
Test local LLM connectivity and inference.

### Test LLM Tools
```bash
python test_llm_tools.py
```
Exercise the tool-calling loop (Kalshi prediction markets + earnings lookup).

### Fix Imports
```bash
python scripts/dev/update_imports.py
```
Automatically fix Python import paths in scripts.

### Regenerate News
```bash
python scripts/research/regenerate_news.py
```
Regenerate news data for existing alerts.

### LLM Watchdog
```bash
python scripts/launchers/llm_watchdog.py
```
Monitor LLM server health and auto-restart if wedged.

---

## Research & Test Scripts

One-off experiments and targeted tests (not part of the daily pipeline). Highlights:

- `scripts/research/run_meta_deep_research.py` — local agentic deep research benchmark (Qwen3.8-27B vision, `force_local=True`)
- `scripts/research/compare_meta_deep_research.py` — local vs frontier-cloud deep research A/B benchmark
- `scripts/research/test_llm_code_interpreter.py` — verify the LLM drives `execute_python_code` against `datawindow.csv`
- `scripts/research/test_vision_chart.py` / `test_vision_targeted_levels.py` — chart vision checks
- `scripts/research/test_candlestick_patterns_plugin.py` / `test_order_flow_plugin.py` — plugin unit checks
- `scripts/dev/test_meta_vision.py` / `test_vision_recognition.py` — vision recognition dev tests
- `test_finnhub.py`, `test_kalshi.py` — client smoke tests

**Unit tests**: `tests/` (pytest) — trigger gaps, scenario model, response model, price client, position state, CSV adapter, config.
```bash
pytest
```

### Test suite speed & parallelism (measured 2026-11-19)

- **Serial is faster than parallel here.** `-n 4 --dist loadfile` took **71.2s** on the desk/DB subset vs **23.7s** serial: the wall clock is dominated by per-process network timeouts (Schwab 2.5s chain timeouts, Alpaca circuit breakers re-established in every worker), not CPU. `pytest-xdist` is installed — use `-n auto --dist loadfile` only for pure-CPU files (`test_pattern_miner`, `test_research_scorecard`, `test_options_geometry_gate`), never as the default.
- **Never touch the network in a unit test.** `test_expired_itm_income_settles_at_intrinsic_not_free_win` called `evaluate_all_suggested_trades`, whose bar prefetch hit yfinance for the fake ticker `ITM_CSP` and cost **67.67s** — now **0.1s** by patching `src.tracking.execution_validator.get_bars_since_date`. Patch the fetcher, don't name a real ticker to "make it work".
- **No duplicate test names in a file.** Python lets a second `def test_x` silently shadow the first, so one copy never runs (found in `test_batch_eval_scope.py`). Grep before adding.
- **Windows pytest temp workaround:** if tests pass but pytest exits 1 with `PermissionError: [WinError 5] ... pytest-of-Revanth\\pytest-current`, rerun with `--basetemp=C:\\Users\\Revanth\\AppData\\Local\\Temp\\stock-pytest`; the default temp symlink/junction is broken outside the test suite.
- **Three tests skip unconditionally** because their fixtures are not produced: `test_alert_setups.py:30` (`honest_entry_replay`), `test_b4_judge_and_extractor.py:228` (GOOGL 2026-09-30 datawindow), `test_phase0_gates.py:114` (`rejected_plans` snapshot). They document intent; delete them only when the fixtures are formally abandoned.
- `tests/ui_wiring_audit.py` declares no tests by design — run it directly (`python tests/ui_wiring_audit.py`) to verify every `onclick` handler resolves; it is not collected by pytest.



## Off-exchange / dark-pool tape (`src/data/darkpool.py`) — descriptive only

Measured Oct 2026: inferred buy%, block direction and volume clusters have no era- or ticker-half-stable edge (3,190 + 876 intraday events; 35k R:R events x FINRA off-exchange share / short-volume ratio 2018-2026). Do not arm alerts, scores or stops from them; Tastytrade alert sync is disabled. Window is the last <=10k regular-session trades (minutes reported in `window_minutes`), odd lots and non-price conditions excluded, direction by NBBO quote rule with tick fallback, midpoint unclassified. Each fetch is recorded in `data/darkpool_ledger.jsonl`. Full evidence and the reproduction script live in the Pine repo (`AGENTS.md`, `data-windows/scripts/offexchange_edge.py`).

## Net dealer GEX — descriptive only (`src/data/gex.py`)
Snapshots append to `data/gex_ledger.jsonl` (one per ticker per 30 min; `GEX_NO_LEDGER` disables) for later scoring. **Cash indexes (SPX/NDX/VIX) use broker feeds first**: Schwab quotes/candles/chains map canonical `SPX`/`NDX`/`VIX`/`RUT` to `$SPX`/`$NDX`/`$VIX`/`$RUT` via `schwab_client.to_schwab_symbol` (post-TDA format, no `.X`); Tastytrade DXLink serves live index `Trade`+`Summary` quotes, `/market-metrics` IVR, and `/option-chains/{sym}/nested` + DXLink `Summary.openInterest` + `Greeks.volatility` as live GEX fallback before yfinance (`^SPX`/`^NDX`). AM-settled 0DTE index contracts (`settlementType == "A"`) are excluded after 09:30 ET on OPEX Friday. `etf_flow_engine.CASH_INDEX_GEX_SYMBOLS` polls SPX/NDX live quotes (15s) + GEX (120s) under `matrix["index_gex"]` (sidecar — NEVER in `etfs`: no volume/VWAP/RVOL structure exists for cash indexes). `options_skew_gex_plugin` takes flip/regime from here (None/UNKNOWN when unavailable). Calls +, puts − (assumed dealer sign), BS gamma from each contract's IV, flip = spot where net GEX crosses zero (±10%). Scopes: 0-1 DTE and ≤45 DTE. Source Schwab → Tastytrade → yfinance. Unmeasured; context line in the 0DTE prompt, never a gate. `format_gex_block` uses it; old OI walls remain as fallback, relabelled.

---

## Event-driven discovery (Nov 1 2026)

Catalyst-based candidate sources, each pre-registered before its first run. Gate (all required, primary trigger only): mean rel > 0 in all 4 eras (2006-11, 12-16, 17-21, 22-26), mean rel > 0 in both ticker-hash halves, median rel >= 0, n >= 500, fire rate < 5% of name-days, mean rel - 0.10% > 0. Rel = 21-bar hold return minus the mean of all names entering on the same date.

| Study | Script | Result | Action |
|---|---|---|---|
| Post-earnings drift (8-K 2.02) | `scripts/research/pead_study.py` | PASS. n=1,144, 225 names, mean rel +0.71%, median +0.21%, eras +1.16/+0.40/+0.88/+0.49% | Wired as `src/tracking/earnings_drift_scan.py`, lane `EARNINGS_DRIFT`, UNMEASURED |
| Insider cluster buys (Form 345 P) | `scripts/research/insider_cluster_study.py` | FAIL. n=1,364, mean +0.59%, median -0.19%, era 2012-16 -0.26% | Not wired |

Caveats on the PEAD pass: the measured universe is today's surviving names (survivorship inflates it), the variant without the hold condition does better (+0.90% mean, n=2,110), and the gap-down negative control has a positive mean (+0.19%). Variant (b), gap plus EPS surprise, is NOT_RUN because full-history EPS surprise is not available free. The live universe is the screener constituents, not the measured 544 names. Parity check: the live bar test reproduces 1,134 of the 1,144 study events.

Other notes: 8-K timing is unknown, so pre-market releases are missed by design. Form 345 quarters 2026q2-q4 are not published on the SEC mirror, so the insider sample ends 2026q1. Local `sec_edgar_client` certifi TLS context fails on this Mac; the studies use the system trust store with only the SEC User-Agent header, because the client's Host header makes www.sec.gov return 404.

Mover table fix (`catalyst_ledger.log_movers`): one Alpaca batch for the wider screener universe, Schwab per-name only when the batch is empty, and a warning with the count of names with no bars. The empty table most likely came from bar failures logged at debug level (the server log has no per-name reason).

---

## Trading Execution, Dual-Lens & Idle-GPU Invariants (Nov 2026)

1. **Dual-Lens Decision Contract (`src/ui/routes/research.py:_build_dual_lens_decision`, `web/research.html`):**
   - Every ticker research & trades view must surface **both** lenses side-by-side:
     - **`without_position` (Standalone Fresh Capital):** Never let `MANAGE` mode (`entry_zone = 0.0`) hide standalone `2.0R+` pullback zones or pyramid tranches.
     - **`with_position` (Portfolio & Core-Compounder Aware):** Core compounders (`GOOGL`, `AMZN`, or `>= 10%` portfolio weight) are **held unless business fundamentals materially break** — never trimmed on chart noise. Tactical adds factor in portfolio concentration (`>= 25%` -> pullback limits only) and 100-share covered-call lot rounding per Schwab account.

2. **Stateful Tranche Engine & Strict Arrival Catalyst Check (`src/logic/layered_entry.py`, `run_watch_alerts.py`):**
   - **Inverse-Pyramid Sizing:** `build_layers(..., pyramid=True)` spaces rungs `>= 0.35 ATR` apart (`25% / 35% / 40%` shares) and enforces volatility-scaled stop buffers (`>= 1.0x ATR` when daily `ATR/spot >= 4%`, `>= 0.75x ATR` on calmer names; **never** `stop + $0.01`). Stage-4 names run `LIMITS_ONLY` (no market starter).
   - **Hard Invariants:** `new_stop >= initial_stop` (**one-way stop ratchet** — ratchets up to breakeven at `+1.0R` and `+0.5R` on `50%` `T1` scale-outs, never widens downward on dumps) and `open_risk_usd + armed_risk_usd <= risk_budget_usd (1R)`.
   - **`arrival_catalyst_check()`:** Fast (`<= 8s` bounded, SHA-1 cached) local JSON-only 3-verdict check (`THESIS_INTACT | CATALYST_WAIT | THESIS_BROKEN`) on `L1/L2/L3` touches and `>= ±2.5%` active-trade shocks. Pre-plan headlines (`< plan_date`) are stripped deterministically, and `THESIS_BROKEN` is accepted **only** if `cited_headline` (`>= 12` chars) matches verbatim in post-plan news (preventing red-candle recency-bias panics).
   - **`level_engine` & Sync Protection:** `build_armed_levels()` arms only `status == "ARMED"` rungs; same-date `upsert_watch_target()` preserves live recalibrated `layers`.

3. **Volatility-Shield Spreads, Market-Tide Routing & Honest Audit (`data_window_filter.py`, `options_menu.py`, `suggested_trades_auditor.py`):**
   - **Alpha Ranking:** Boost Quiet Bases (`-3% <= ret_10d <= +3%`), Shallow Pullbacks (`-10% <= ext_pct <= 0%`), RS Leaders (`rel10_pre >= +2%`), and Low-IV Coils (`IVR < 30`); hard-demote falling-knife longs (`ret_10d < -3%` or `ext_pct < -10%`).
   - **Vol Shield (`ATR/spot >= 4%` or `P(Stop 21b) >= 60%`):** Promote 30–45 DTE defined-risk spreads (`BULL_CALL_SPREAD` / `BEAR_PUT_SPREAD`) over tight-stop shares. Debit verticals are audited with `stop_loss=0.0` (strike-capped `1R` max loss, immune to whipsaws, settled cleanly at `+75%` max profit / `T1` / expiry). Swing shares use daily-close stops with a `-1.5R` intraday circuit breaker (`close_only_stop=True, catastrophic_r=1.5`).
   - **Bear Tide (`SPY <= 20 EMA`):** Block bullish short-put income (`CSP` / `BULL_PUT_SPREAD`) only — never block debit call spreads; promote Stage-4 shorts to `STAGE4_BEAR_PUT` (`BEAR_PUT_SPREAD` only) and pair Long RS Leaders with a `1:1` `beta_hedge`.
   - **`LAYERED` Audit Grouping:** Group `LAYERED_L1..L3` by `(ticker, date)` as one `1R` position (weight per-rung `R` by `1/n_rungs`) and preserve resolved statuses across `watch_targets` expiry syncs.

4. **0DTE Index Engine & 5-Factor Direction Compass (`index_trade_engine.py`, `etf_flow_engine.py`, `routes/research.py`):**
   - Pre-price live 0DTE Opening Drive Call/Put + provisional Iron Condor during `09:30–09:45 ET` (`OR_FORMING`), require symmetric wings + positive natural 4-leg bid/ask credit, include `V_RECLAIM_LONG` / `INDEX_CAPITULATION_RECLAIM_LONG`, and surface the 5-Factor Direction Compass (`VWAP+OR+RVOL`, `0–7 DTE 25Δ IV Skew`, `VIX+SMH/IWM Lead`, `0DTE GEX`, `Kalshi Odds`). Keep all new lanes `UNMEASURED` and score via `scripts/research/score_forward_lanes.py` until `n >= 200`.

5. **Idle-GPU Autonomous Backfill (`src/ui/services/research_queue.py:backfill_idle_gpu_queue`):**
   - When both queues are empty and `local_llm_status()` is `"online"` (server boot is managed externally), `_watchdog_loop()` enqueues `1` `tier='MID'` (`$0` local GPU) job at a time in strict order: (1) non-`CUT` `READY_FOR_RESEARCH` candidates, (2) held Schwab core equities lacking today's report, (3) stale (`> 3d`) `watch_targets` closest to entry zone.

6. **Dossier telemetry parity (`rs_core_engine.py:spy_regime_from_closes`, `quant_facts.py`, `deterministic.py:build_report_obj`):**
   - The 4-phase SPY regime (`BULL_UPTREND / REBOUND_RECOVERY / ACTIVE_WATERFALL / SECULAR_BEAR` + `swing_gate_open`) has ONE pure implementation, `spy_regime_from_closes(closes, as_of)` — `spy_regime()` (live gate) and the dossier's `quant.spy_regime` both call it on their own close series, so a cold worker subprocess prints the exact phase the prompts/gates used. Never re-derive the phase anywhere else, and never call `spy_regime(cache_only=True)` from a worker (the memo is empty there).
   - `{T}_report.json` carries `horizon_1m_conflict` (top level) and `audit.adversary_revised` / `audit.adversary_first_fail`; `GET /api/research/{ticker}/report-json` backfills all three from `{T}_watch_levels.json` for dossiers built before those fields existed, and feeds `_build_dual_lens_decision` the quote-router live price (falling back to frozen `as_of`).
   - Decision tab (`web/static/js/research_report.js`) splits `audit.withheld` into citation-withheld lines, mechanical contract rescues (`stop snapped`, `ENTER downgraded to ARMED`, `scenarios[..]: normalized`) and dropped scenarios / stop-reference fixes, and renders `unverified_fields` collapsed — keep these categories distinct; "numbers in no source" must never describe a deliberate code repair.

## Measurement rules (Dec 2026)

- **Maturity before reading.** `measurement_status.report()` (`/api/notifications/trust` -> `measurement`) says what can be read now. A surface needs `MIN_READ=30` MATURE rows over `MIN_DATES=10` distinct dates (`src/tracking/measurement_stats.py`); raw row counts are not maturity (outcome_attribution had 522 rows and 12 mature on 2026-12-04).
- **Effective n is dates, not rows.** Use `date_clustered`. Compare PASS vs REJECTED (or any two groups) matched by date on excess returns (`h - s`, stock minus SPY), duplicate (ticker, date) cells collapsed (`research_scorecard._gate_matched`).
- **Compare models only on the same items** and report skill against the base rate (`get_superforecasting_stats`: `brier_skill`, `paired`). The two superforecasting models are asked different questions, so a raw Brier comparison is invalid. In `src/tracking/superforecasting_auditor.py`, structured `touch` predictions infer `BELOW`/`ABOVE` against the report-date close (`get_report_date_close`) and grading stops strictly at `target_date` (inclusive, no +2d lookahead). Because `upsert_superforecasting_prediction` uses `COALESCE`, re-grading history requires backing up `data/research_watch.db` and resetting `actual_outcome`, `brier_score`, `evaluation_price`, and `evaluated_at` to `NULL` before re-running the audit.
- **Label provenance.** Stress ledger rows carry `src` (live, backfill) and `missing_components`; reconstructions use revised closes. `market_stress.backfill_ledger()` fills gaps only. Live rows before 2026-12-04 use the pre-fix lookback alignment (phantom 2026-11-26 row).
- **Forward beats replay.** `recovery_study` and the episode scorecard definitions were written after the Nov 2026 episode, so they are post-hoc descriptive and never gate anything; only episodes starting after 2026-12-04 are out-of-sample.
- **No retuning on the data that judged a rule.** Weights, bands and gates stay as pre-registered; a failed validation is recorded, not tuned away.
- **Collectors ship before analyses.** Forward-only data cannot be backfilled: `veto_exit_log`, `copilot_turn_meta`, `agent_look.levels_json`, stress `src`/`missing_components`.
- **Restarts.** The backend, UI and ingestor load code at start. After a change, restart through `scripts\launchers\start_ui.bat` (it restarts a backend running old code). `main.py --loop` has no single-instance guard: after a restart check for stray duplicates (2026-12-04 found two, one 11 days old, both running stale code that sent a reasoning effort the Qwen4 chat template rejects).

## Paper-Only 0DTE Logger (Dec 2026)

- **Engine**: `src/logic/intraday_engine.py` (unmodified port of 0DTE call entries in `revanth-weekly-direction.pine`: `signals(bars5, daily, bars1)`, `replay(sig, bars)`). Do not alter its rules.
- **Logger & scorer**: `src/tracking/paper_0dte.py` writes to `paper_0dte` in `trading_alerts.db` (`UNIQUE(source, ticker, date, kind)` via `INSERT OR IGNORE`, keeping first `ENTRY` and first `EARLY` per ticker/day with `signal_time, logged_time, entry, stop, t1, t2, risk, score, live_quote, replay_r, quote_r, scored_at`). Never opens positions, never pushes, and never calls any AI/LLM.
- **Schedule**: `src/tracking/backend_tasks.py:_tick_paper_0dte` runs on NYSE trading days once per minute from `09:31`–`10:01 ET` (no overlapping runs via `_running` + `last_paper_0dte_minute`) for distinct `strategy='Intraday'` tickers alerted in the last 60 days.
- **Data rules**: Schwab RTH-only candles (`get_intraday_candles(..., need_extended_hours_data=False, allow_yf_fallback=False, timeout=12.0)`: 5m `lookback_days=25, lookback_bars=2000`; 1m `lookback_days=2, lookback_bars=1500`; ~300d Schwab daily cached per `(ticker, day)`). Converts to `America/New_York`, filters to `[09:30, session_close_hm(d))` (holiday- and half-day-aware), drops the still-forming 1m bar, rebuilds today's 5m bars from 1m, drops today's daily row, skips and logs missing/stale data, and ignores signals not dated today or later than `now`.
- **Post-close scoring**: After `last_closed_session(now, close_pad_min=10)` (`13:10 ET` on half-days, `16:10 ET` normal), `score_pending_rows()` calls `replay()` on that day's 5m bars from `signal_time` (building the first partial 5m bar from 1m when `EARLY` starts mid-bar), saving both `replay_r` (from `entry`) and `quote_r` (from `live_quote`). Incomplete rows and rows older than 45 days are excluded from automatic retry loops (`has_unscored_rows`).
- **Pine `EARLY` short-circuit**: Alerts with `event='EARLY'` are stored in `paper_0dte` (`source='pine', kind='EARLY'`) and immediately marked `PROCESSED` / `COMPLETED` / `PAPER_ONLY: Pine EARLY` — no position, push, AI call, or `intraday_signals` row — checked before the auto-triage queue in `auto_triage_daemon.py`, `main.py` (`ingest_alert_fast`, `replay_unrouted_alerts`, `process_alert_enrichment`), `alert_evaluator.py` (`evaluate_alert_gated`, `evaluate_alert_payload`), and `position_monitor.py` (`_handle_alert`).
- **API & tests**: `GET /api/intraday/paper` (`src/ui/routes/intraday.py`) returns `count`, `win_rate`, and `avg_r` (plus `quote_*`) by `(source, kind)` and `matches_by_day` (Python `ENTRY` vs Pine call `ENTRY`). Tests live in `tests/test_paper_0dte.py`. Restart backend and tracker after changes.
