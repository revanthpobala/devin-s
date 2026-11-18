# Repo Audit — 2026-11-18 (Verified)

Full-codebase audit of `/Volumes/Stock` (~90k lines, ~350 Python files across `src/`, root entry points, and `scripts/`), followed by direct source + test verification of every high-priority finding.

Nothing in this document has been applied — it's verified findings and execution batches, organized by what to do first.

---

## 1. Bugs to fix first (severity: high — verified against source & tests)

| # | Bug | Location | Verified Fix |
|---|---|---|---|
| 1 | `getattr` on dict + wrong dict keys kills the screener priority override — `p` is a dict, and candidate dicts store `"priority_score"` (not `"score"`) and `"lane"` (not `"cand_lane"`), so even a naive `p.get(...)` would only be 1/3 fixed | `src/screener/schwab_pre_move_scan.py:1589-1594` | `p_tier = str(p.get("priority_tier") or "")`, `p_score = float(p.get("priority_score") or p.get("score") or 0)`, `p_lane = str(p.get("lane") or p.get("cand_lane") or "").upper()` |
| 2 | `market_hours_only` clobbered in both factory & CLI — `start_continuous_screener_daemon(market_hours_only: bool = False)` and CLI `action="store_true"` (defaults to `False`) both override `config.SCREENER_MARKET_HOURS_ONLY` (`"true"`), sweeping 983 tickers every 10 min through nights/weekends | `src/screener/continuous_screener_daemon.py:1076,1199`; `run_continuous_screener.py`; callers `daemon_manager.py:267`, `run_backend.py:49` | Default `market_hours_only: Optional[bool] = None` in factory and `default=None` on CLI flags so `config.SCREENER_MARKET_HOURS_ONLY` wins unless explicitly overridden |
| 3 | TradingView scraper broken on macOS/Linux — `_ProfileLock.acquire()`/`release()` unconditionally `import msvcrt` (Windows-only) → `ImportError` swallowed → waits 180s → every scrape raises `RuntimeError` | `run_swing_research.py:176-207` | Branch `os.name == "nt"` (`msvcrt.locking`) vs POSIX (`fcntl.flock(..., LOCK_EX \| LOCK_NB)` / `LOCK_UN`) |
| 4 | Crash on missing/non-numeric score — `evaluate_risk_vetoes` does `score < mid_morning_threshold` / `score < 88` with `score` able to be `None`; unscored alerts crash with `TypeError` during 10:30–11:30 ET and 13:15–14:45 ET (never opened or logged). `int(float(score_raw))` and `float(payload.get("rvol", 0))` also raise `ValueError` on non-numeric strings | `src/tracking/alert_evaluator.py:353,391`; `src/tracking/position_monitor.py:991-1006` | Fail-closed (`score is None or score < threshold`) inside time-window gates + tolerant numeric parsing for `score_raw` and `rvol` |
| 5 | GOOGL trigger fabricated — `restore_demoted_trigger` returns hardcoded `355.0` in 3 branches when `sym == "GOOGL"` and `breakout_demoted_reason` is absent/unparseable; real arbitration trigger is **$356.83** (`355.0` is the options put wall). Verified safe against `tests/test_googl_prior_plan.py` (tests recover via regex, not the hardcode) | `src/tracking/level_engine.py:67-79`; cf. `plan_repair.py:322`, `tests/test_googl_prior_plan.py:45-48,188-204` | Delete the 3 `if sym == "GOOGL": return 355.0` branches; return `(0.0, ...)` when no real trigger is recoverable |
| 6 | `--min-score` frozen on SHORT path & misleading on LONG path — for LONG setups, `min_conviction_score` is *intentionally* retired in favor of the measured PB funnel; for SHORT setups (`_dispatch_eligible`), `from src.config import SCREENER_MIN_CONVICTION` reads the value frozen before `os.environ["CONTINUOUS_MIN_CONVICTION"]` is set | `src/screener/schwab_pre_move_scan.py:1337-1343`; `csd.py:220,1206`; `run_continuous_screener.py:138,147` | Read `float(os.getenv("CONTINUOUS_MIN_CONVICTION", config.SCREENER_MIN_CONVICTION))` dynamically at use-sites; clarify CLI help/log that PB funnel gates longs and `--min-score` gates shorts |
| 7 | CI broken — `pyproject.toml` declares `readme = "README.md"` which does not exist on disk → `pip install -e .[dev]` in `.github/workflows/ci.yml` fails at `setuptools.build_meta` metadata generation | `pyproject.toml:9`, `.github/workflows/ci.yml:21` | Drop `readme = "README.md"` (or add minimal `README.md`) |
| 8 | `--local` documented in AGENTS.md but unwired end-to-end — `run_deep_research.py` has no `--local` flag, and `pipeline.run_deep_research(...)` doesn't even accept `force_local` (even the shadowed `src/logic/deep_research.py` shim passes an unaccepted kwarg) | `run_deep_research.py:120-189`, `src/logic/deep_research/pipeline.py`, `pass2.py` | Add `--local` to `run_deep_research.py` and thread `force_local: bool = False` through `pipeline.run_deep_research` → `pass2` |
| 9 | Stale `{ticker}_watch_levels.json` on disk — written at `arbitration.py:775-781` *before* lines 841–907 populate `limit_price`, `trigger_price`, `suggestion_id`, `signal_pack`, `fade`, `action_long`, `ext_z`, `atr_at_signal`, `zone_rr_flags`, `rr_at_market_at_signal`, `datawindow`, `actionable`, and `ticket`. Verified compatible with `tests/test_arbitration_c1_demotion.py` | `src/logic/deep_research/arbitration.py:775-933` | Move/re-write both `watch_path.write_text(...)` calls right before `upsert_watch_target(watch_data)` at line 932 |
| 10 | EOD block fires on weekends — 14:30 MT EOD block (`flatten_eod_intraday_positions` + nightly stats + `--autonomous` screener) has no weekday check | `run_market_orchestrator.py:303-307` | Add `now_mt.weekday() < 5` |
| 11 | Prompt data fetched then silently dropped (`options_block` & `darkpool_block`) — `pipeline.py:765` builds and passes `options_block` (GEX + TV strategies) to `build_user_prompt`, which accepts the param at `context_builder.py:391` but **forgets `{options_block}` in the f-string**; conversely, `build_user_prompt` has `{darkpool_block}` at line 458 and `live_fetcher.py` fetches `ctx.darkpool_block`, while `pipeline.py:753-768` **forgets to pass `darkpool_block=ctx.darkpool_block`** | `src/logic/deep_research/context_builder.py:391-460`; `src/logic/deep_research/pipeline.py:753-772` | Interpolate `{options_block}` in `build_user_prompt` and pass `darkpool_block=ctx.darkpool_block` in `pipeline.py` |

### Security (verified)

- **CORS any-origin + credentials** — `src/ui/app.py:45` comments `# Explicit origins - no wildcard with credentials`, then line 54 sets `allow_origin_regex=r"^https?://.*"` with `allow_credentials=True`. Auth middleware only guards when `COCKPIT_TOKEN` is set → any website can issue credentialed requests to the cockpit API. **Fix:** remove `allow_origin_regex` or restrict to loopback (`r"^http://(localhost|127\.0\.0\.1)(:\d+)?$"`).
- **Secrets hygiene (working tree + full git history verified clean)** — `.env`, `service_account.json`, `data/`, `kalshi/` keys are gitignored; `git ls-files` tracks only `.env.template`, and `git log --all --oneline -- service_account.json .env` returned **empty** (never committed in history).

### Smaller bugs

| Bug | Location |
|---|---|
| `close_position` always logs `Net P&L: $+0.00` — computes `total_pnl` locally but never assigns `rec["net_pnl"]` (only EOD path does) | `src/tracking/position_state.py:455 vs 370,572` |
| `get_ticker_news` ordering bug — early `return` without Alpaca keys makes the Finnhub path unreachable (Finnhub needs no Alpaca key) | `src/clients/news_client.py:202-214` |
| `backfill_news` argv bug — `sys.argv[1]` treats `--date` as the date/sheet name | `src/data/backfill_news.py:179-182` |
| `backfill_alerts` dry-run infinite loop — `continue` before persisting → same batch every cycle; `--max-cycles 0` never terminates | `src/data/backfill_alerts.py:127-147` |
| `get_readonly_connection` creates/touches a missing DB file before opening `mode=ro` — a read-only query creates the DB | `src/tracking/db_locks.py` |
| `research_gate`/`screener_gate` swallow corrupt gate files → report "inactive", silently disabling cross-process throttling | `src/tracking/research_gate.py`, `screener_gate.py` |
| `set_screener_busy` not cleared on early returns/exceptions → "screener busy" for up to 180s TTL after failed scans | `src/screener/schwab_pre_move_scan.py:1767,1784,1790,1925` |
| `logging.basicConfig` at module import clobbers host logging | `src/logic/deterministic_cascade.py:14`; `src/screener/schwab_pre_move_scan.py:177-180` |
| `level_validation.validate_levels` mutates caller's `plan` dict in place (targets_rebuilt path) | `src/logic/level_validation.py:~400-470` |
| `zone_arrival_evaluator` prints `Tactical Stop` twice in playbook string; no-zone targets always report `in_zone=True` | `src/logic/zone_arrival_evaluator.py:66,251` |
| `InstrumentedLock.acquire` calls `inspect.stack()` on every acquisition — DB hot path cost | `src/tracking/db_locks.py` |
| `csv_adapter.is_young_stock` unbounded `period="max"` history download per short CSV; second fallback imports nonexistent `src.data.alpaca_client` (dead code hidden by bare except) | `src/data/csv_adapter.py:35-46` |
| `kalshi_client` naive substring matching ("cpi" matches "receipt") | `src/clients/kalshi_client.py:76-81` |
| `scripts/run_arbitration_pass.py` hardcoded `D:\My-Projects\Stock` — imported by `/api/research/arbitrate/{ticker}` endpoint | `scripts/run_arbitration_pass.py:21` |
| Latent NameErrors — `arbitration.py:17` uses `Dict`/`Any`, `pass2.py:58` uses `Optional`, none imported (survive only via `from __future__ import annotations`) | `arbitration.py:17`; `pass2.py:58-59,114-115` |
| `resolve_triage` annotated `-> dict` but returns a tuple | `src/logic/deep_research/artifact_loader.py:217-264` |
| `scripts/test_cat_validation.py` imports `_check_levels` — renamed to `check`, crashes on import | `scripts/test_cat_validation.py` |
| `_post_research_sync` subprocess has no timeout (can hang worker forever) | `src/streaming/edge_scanner_bridge.py:475-476` |
| Per-column `.dropna()` misaligns OHLC arrays when NaNs are scattered | `conformal_prediction_plugin.py:60-62`, `monte_carlo_plugin.py:68-70` |
| Stale `_ACTIVE_BRIDGE` after bridge exit → `manual_dispatch` routes to dead bridge | `src/streaming/edge_scanner_bridge.py:166-179,304-347` |
| SHORT manual dispatch is a guaranteed dead end — `run_autonomous_screener_pipeline` filters `side == "SHORT"` out of fresh_picks | `src/screener/schwab_pre_move_scan.py:1433` |
| `darkpool._save_disk_ai_cache` read-modify-write of whole JSON file per symbol, no lock | `src/data/darkpool.py:524-539` |

### Perf hotspots

| Issue | Location |
|---|---|
| SPY candle history (multi-thousand dict list) serialized into backend snapshot every 3s | `schwab_pre_move_scan.py:251`; `csd.py:324,541`; `run_backend.py:75-121` |
| `_is_held_in_portfolio` broker API round-trip per ticker (up to DEEP_RESEARCH_CAP calls per run) | `pipeline.py:164-182` |
| `ensure_suggestions_schema` runs ~30 ALTERs + coalesce + dedupe on EVERY insert/read | `src/tracking/suggestions_ledger.py:81-345` |
| `auto_triage_daemon` up to 3 unbatched sqlite connects per alert + lazy ALTER in hot loop | `src/tracking/auto_triage_daemon.py:477-556` |
| `notification_center` opens conn + runs 4 DDL per operation under UI polling | `src/tracking/notification_center.py` |
| `watch_manager.get_last_alerts_for` N+1 query per ticker | `src/tracking/watch_manager.py` |
| `missed_moves` walks `data/triage/*` and `data/raw/*` parsing every JSON on every call | `src/tracking/missed_moves.py:100-192` |
| `earnings_move.append_ledger` re-reads whole JSONL per append → O(n²); `score_ledger` serial network fetches | `src/logic/earnings_move.py` |
| `gex._yfinance_contracts` serial `option_chain(exp)` per expiry | `src/data/gex.py:154-164` |
| Unbounded in-memory ledgers `_LEDGER_SEEN`; unbounded module caches `_DW_CACHE`/`_TRIAGE_CACHE`/`_DOSSIER_CACHE`/`_PREFETCH_CACHE` | `src/data/darkpool.py:37`, `gex.py:25`; `artifact_loader.py:13-15`, `prefetch.py:10` |
| `_load_or_fetch_gex` trusts any existing `{ticker}_gex.json` with no freshness check | `src/logic/deep_research/live_fetcher.py:97-105` |
| `prompt injection surface`: `alert_parser` email bodies fed to LLM prompts unbounded (no length cap) | `src/logic/alert_parser.py` |

---

## 2. Dead code — verified unreferenced (~4,500+ lines)

### Whole files

| File | Lines | Why dead |
|---|---|---|
| `src/data/import_all_history.py` | ~560 | Broken on arrival: calls `gmail._extract_body`/`gmail.parse_alert` which don't exist as methods → AttributeError swallowed → no-op. Superseded by `backfill_alerts.py` |
| `src/streaming/schwab_streamer.py` | ~297 | Never started/subscribed anywhere; sole consumer `quote_router.get_latest_quote` always returns `None` (its 9-line fast-path block also dead) |
| `src/utils/tv_export.py` | ~365 | Never imported; one-off CLI with hardcoded `OUTDIR = ROOT/"batty3"`; relocate to `scripts/` if kept. `--since` flag is dead (ignored) |
| `src/logic/deep_research.py` | ~67 | Shim shadowed by `src/logic/deep_research/` package — imports always resolve to the package. Only `__main__` reachable via direct `python` invocation (it holds the `--local` flag — port before deleting) |
| `src/logic/buy_precedent.py` | ~80 | `get_latest_buy_precedent`/`format_buy_precedent` have zero imports |
| `src/logic/validate_levels.py` | ~11 | Alias module; all 13 callers use `from src.logic.level_validation import validate_levels` |
| `src/logic/watch_ranker.py` | ~16 | `score_data_window` is a documented no-op returning `None` (LightGBM path removed); sole caller assigns to `rank_model_score` |
| Root: `forward_log.py` | ~5 | `import *` alias; no `__main__` in target, no consumers |
| Root: `scratch_test_ui.py`, `scratch_test_flow_page.py`, `_test_script_0.js` | ~500 | Scratch files |
| Root: `=` (empty file), `desktop.ini`, `plans/csv-dw` | — | Stray artifacts |

### Dead functions / blocks

| What | Location | Size |
|---|---|---|
| Schwab order-execution block: `_ensure_trading_enabled`, `place_equity_order`, `place_options_order`, `poll_for_fill`, `cancel_order` — zero callers, never wired | `src/clients/schwab_client.py:1164-1345` | ~182 |
| ⚠️ **DO NOT DELETE YET** — Legacy research engine (`RESEARCH_ENGINE="legacy"`): `run_arbitration`, `output_writer.py`, `_build_judge_sys_prompt` — contract mode is default in `pipeline.py`, **HOWEVER** live UI route `POST /api/research/arbitrate/{ticker}` (`src/ui/routes/research.py:2912` → `scripts/run_arbitration_pass.py`) and 4 active test suites (`test_arbitration_c1_demotion.py`, `test_arbitration_watchlist_sync.py`, `test_b4_judge_and_extractor.py`, `test_judge_prompt_rubric.py`) call `run_arbitration` directly. Keep until endpoint + tests migrate to contract mode | `src/logic/deep_research/arbitration.py`, `output_writer.py` | (~1,100 — keep for now) |
| ⚠️ **DO NOT DELETE WITHOUT TEST RETIREMENT** — `auto_alerts` cloud-alert block — `auto_alerts=False` at every production callsite, **HOWEVER** `tests/test_continuous_screener.py:31,46` explicitly tests `auto_alerts=True` and asserts `alerts_created == 4`. Keep unless intentionally retiring feature + tests | `src/screener/continuous_screener_daemon.py:112-189` | (~80 — gated on test decision) |
| `EXCLUDE_BIOTECH` gates — module constant `False` nobody sets; `load_biotech_exclusion_set()` still parses `data/SP500.csv` every scan | `src/screener/schwab_pre_move_scan.py:195,198-215,324-334,448-458,1777` | ~26 + wasted work |
| `data_window_filter._self_test` + `__main__` — embedded manual tests; real pytest files cover this | `src/logic/data_window_filter.py:1656-2014` | ~355 |
| *(Moved to Bug #11 — wire in, do not delete)* `options_block` & `darkpool_block` prompt wiring | `context_builder.py:391-460`; `pipeline.py:753-772` | — |
| `LiveContext.social_block` / `market_sentiment_block` — never populated; written always-empty to `save_deep_context` | `live_fetcher.py:23-25,275-283` | — |
| `run_ponytail_pm_review` — public API, only a test script uses it | `pipeline.py:33-82`; `__init__.py:2` | ~50 |
| `ReportMetrics` + `extract_metrics` — sole caller discards it | `output_writer.py:13-99` | ~60 |
| `backfill_legacy.py` — one-shot audit→suggestions backfill; only tests + `__main__` | `src/tracking/backfill_legacy.py:20-126` | ~106 |
| `BACKFILL_MISSED_MOVES` hardcoded frozen rows | `src/tracking/missed_moves.py:21-50` | ~30 |
| `etf_flow_engine.check_etf_alignment` — test-only | `src/data/etf_flow_engine.py:760-852` | ~93 |
| `llm_client._fetch_ohlc_df_fallback` — superseded | `src/clients/llm_client.py:1071-1145` | ~75 |
| `search_client.get_deep_research_context` — only caller is its own `__main__` | `src/clients/search_client.py:332-393` | ~61 |
| `options_client.get_live_option_quote` | `src/clients/options_client.py:877-932` | ~57 |
| `earnings_client.check_earnings_safety` | `src/clients/earnings_client.py:398-414` | ~18 |
| `news_researcher._ddgs_search_cached` + cache + sem — sole callsite commented out | `src/clients/news_researcher.py:16-35` | ~17 |
| `schwab_client.get_last_price` | `src/clients/schwab_client.py:342-349` | ~8 |
| `llm_client.fetch_darkpool_levels_tool` — dispatch calls formatter directly | `src/clients/llm_client.py:1809-1815` | ~7 |
| `price_client.format_realtime_quote_text` — test-only | `src/clients/price_client.py:61-65` | ~5 |
| `edge_scanner_bridge.clear_candidates` | `src/streaming/edge_scanner_bridge.py:138-141` | ~4 |
| `feed.warm` — tests only | `src/logic/deep_research/feed.py:68-74` | ~8 |
| `actionable_gate.diagnose_tight_stop_resolution` — zero callers | `src/logic/actionable_gate.py:349` | — |
| Duplicate constant block (`RISK_PCT`, `GRADE_MULTIPLIER`, `DEFAULT_QTY` defined twice) | `src/tracking/position_monitor.py:100-104 vs 128-132` | ~5 |
| `market_tide["candles"]` payload — multi-thousand-dict list returned/stored but never consumed; also bloats 3s snapshot | `src/screener/schwab_pre_move_scan.py:251` | — |
| `_INITIALIZED_DBS` — defined never used while `get_db()` re-queries `sqlite_master` every call | `src/ui/state.py:81,92-97` | — |
| Misc dead vars/imports: `re` (pipeline.py:13), `_call_model`/`_detect_provider` (pipeline.py:141), `urlsplit` (deterministic.py:25), `Tuple` (output_writer.py:8), `dossier_path` param (live_fetcher.py:178), `VERDICT_WORDS` (deterministic.py:1535), `Union` (artifact_cache.py:13), `os`/`re`/`timezone`/`config`/`get_current_price` (zone_arrival_evaluator.py:14-21), `Path` (csd.py:19), `os` (edge_scanner_bridge.py:22), `np` (htf_confluence_plugin.py:10), `List`/`Union` (pine_screener_engine.py:19), `sqz_exit_idx`, `v_col`×3, `clean_sym`×2, `alerts_received`/`dispatches_count`, `min_conviction_score` write-only, `SCHWAB_1000_CSV`, `EXCLUDED_SECTORS`, `hasattr` guards for `_active_research_threads`, `_vol_accumulation_ratio_60d` double-store | various | ~60 |
| `TRIGGERS_ENABLED` env flag — never set anywhere | `src/logic/trigger_gaps.py:28,324` | — |
| `scenario_model.build_scenario(price_series=)` param never read | `src/logic/scenario_model.py:11-28` | — |
| `execution_validator` vestigial outputs: `hit_t2` never set, unused `proximity_tolerance_pct`, `is_reclaimed`/`episode_index`/`modeled_vs_observed` | `src/tracking/execution_validator.py` | — |
| `--auto-deep` flag `store_true` + `default=True` — only `--no-auto-deep` does anything | `src/streaming/edge_scanner_bridge.py:552` | — |
| `benchmark_df` param documented "unused"; `require_pb` never True in production; `register_plugin` extension point with zero callers; `src/plugins/__init__.py` re-exports unused | `pine_screener_engine.py:457-466`; `schwab_pre_move_scan.py:1312,1391`; `plugin_manager.py:41`; `src/plugins/__init__.py:7-10` | — |
| `auto_scrape` legacy flag runs identical pipeline as `autonomous` — collapse to one path | `schwab_pre_move_scan.py:1919-1923 vs 1912-1916` | — |
| `process_alert = process_alert_enrichment` backward-compat alias — no callers | `main.py:571` | — |
| `run_ui.py:25-50` ~25 unused private-symbol imports (makes startup fragile to renames) | `run_ui.py` | ~25 |
| 27 dead scripts (check_* sqlite dumps, patch_* source mutators, hardcoded sync_* scripts, `test_cat_validation`, `scratch_run_swing_research` 346-line stale duplicate, `inspect_pine_plots`, dev/* scratch with hardcoded `D:\` paths) | `scripts/` | ~2,500 |

---

## 3. Structural issues ("faster/better")

### Duplication to consolidate

| Duplicated thing | Sites | Replacement |
|---|---|---|
| `_safe_float`/`_num`/`_f`/`_to_num` safe-float helpers | ≥6 files: `order_flow_plugin.py:95`, `monte_carlo_plugin.py:27`, `options_skew_gex_plugin.py:38`, `conformal_prediction_plugin.py:23`, `level_engine.py`, `candle_service.py:30-37`, `miss_board.py:16-21`, `suggestions_ledger.py:367`, `csd.py:74` | One shared util |
| True-Range / Bollinger / Keltner math hand-rolled | 5 sites: `monte_carlo_plugin.py:100-105`, `squeeze_expansion_plugin.py:45-52`, `schwab_pre_move_scan.py:637-653` & `997-1011`, `pine_screener_engine.py:100-105` | `talib.TRANGE`/`talib.BBANDS`/`talib.ATR` (talib already a hard dep) |
| Tastytrade market-metrics parsing | 3 sites: `tastytrade_plugin.py:53-69`, `csd.py:74-91`, `options_skew_gex_plugin.py:326-331` | Shared `parse_tt_metrics(m)` |
| HTF indicator math (weekly EMA10/20, SMA50, monthly EMA3/6) computed twice under different key spellings | `htf_confluence_plugin.py:47-62` vs `candlestick_patterns_plugin.py:89-142,236-251` | One HTF pass feeding both outputs |
| Session-date arithmetic (weekend-skipping loops) | `scenario_plans._sessions`/`_sessions_between` vs `order_ticket._add_sessions` vs `market_calendar.trading_days_between` | `np.busday_offset`/`np.busday_count` or `pd.bdate_range(holidays=NYSE_HOLIDAYS)` |
| `_get_python_exe` | verbatim in `schwab_pre_move_scan.py:71-80` and `run_market_orchestrator.py:26` | One copy in `src/config` or `src/utils` |
| `_parse_json_lenient` | `process_survivor.py:19-36` duplicates weaker subset of `llm_client._extract_json_response` (5 strategies + json_repair) | Reuse the client helper |
| `strip_html` | `alert_parser.py:8-10` vs `postmortem.py:72-74` | One helper |
| `_linreg_last` hand-rolled OLS | `pine_screener_engine.py:116-130` | `talib.LINEARREG(series, n).iloc[-1]` |
| Proprietary-column blacklist | `pipeline.py:787-792` vs `context_builder.sanitize_dw_for_independent` — same job, two diverging lists | One shared list |
| DW-field float-parse extraction | `pipeline._has_recent_unchanged_research` (~45 lines) vs `arbitration._record_research_completed` (~40) | One helper |
| `format_llm_verdict` GATE branch written twice | `alert_db.py:1174-1194` | — |
| `_maybe_log_eod_digest` / `_log_daily_neutral_digest` near-identical SQL | `main.py:722-824` | Merge with a flag |
| Two near-identical cross-process gate modules (~250 lines each) | `research_gate.py`, `screener_gate.py` | Parameterize `file_gate(name, duration)` |
| Zone-arrival early-return dicts | `zone_arrival_evaluator.py:69-118` | Build once via helper |
| `trade_ideas_generator` repeated `metrics`/`rationale` boilerplate (~14 sites) | `trade_ideas_generator.py` | ~30 lines cut |
| `backfill_news` duplicated fetch→map→batch-write | `backfill_news.py:26-176` | Shared helper |

### Architecture smells

- **Three level-cross evaluators with subtly different rules**: `level_engine` vs `plan_outcome` vs `candle_service.evaluate_levels_against_candles`. Plus three bar-walking lifecycle evaluators (`miss_board`, `suggestion_scorer`, `execution_validator`). One shared evaluator keeps verdicts consistent.
- **~6 SQLite state managers** each with own connect/init/lock boilerplate: `alert_db`, `watch_manager`, `thesis_ledger.db`, `thesis_paper_trades`, `schwab_portfolio.db`, `options_chain_log.db`. Consolidate schema + connection layer. `position_state` (JSON-authoritative) syncs to `alert_db`/`suggestions`/`watch_targets` via best-effort try/except bridges that can silently diverge.
- **`watch_manager.py` is a ~1,858-line kitchen sink**: schema, migrations, thesis persistence, live updates, alert logging, universe placeholders, identity backfill. Split read/write/migration; retire one-time migrations running on every init.
- **Two parallel notification systems**: `notify.py` (delivery/push dedupe) and `notification_center.py` (in-app store).
- **`plan_repair` one-time sweep became permanent runtime** — `restore_demoted_trigger` runs on every plan read forever with 3 hardcoded `sym == "GOOGL"` special cases.
- **Hardcoded personal portfolio narrative** — ~350 lines of literal GOOGL/AMZN/WMT strings and canned advice emitted as live facts. `src/tracking/schwab_portfolio_manager.py:647-995`. Replace with data-driven text from the positions table.
- **`llm_client.py:1212` pokes `plugin_manager._plugins`** — expose `plugin_names()`.

---

## 4. Deps & docs

- **`requirements.txt`**: `lightgbm==4.6.0` has zero code references (LightGBM path removed from `watch_ranker.py`). `beautifulsoup4` used only by one-off `scripts/build_pages.py` — drop if archived.
- **`AGENTS.md` drift**: references nonexistent `scripts/attribution/` (build_dataset.py, attribution.py), `scripts/llm_setup/` (download_model.py, generate_finetune_data.py, test_llm_call.py), `scripts/dev/update_imports.py`, `test_llm_tools.py`, `test_finnhub.py`, `test_kalshi.py`, `scripts/research/compare_meta_deep_research.py`; says `--parallel 3` (code + .bat use 4); says UI port 8080 (default is 8050); says `DEEP_RESEARCH_CAP` default 35 (code default is `0` = uncapped).
- **`ui/app.py`**: deprecated `@app.on_event("startup"/"shutdown")` → `lifespan`; `import os` inside per-request middleware → hoist.
- **`grounded_pack.py` docstring** says "six questions" but `TOPICS` has 7; `pipeline.py` docstring claims `run_deep_research` is "~120 lines" — it's ~890.
- `python-dotenv` `load_dotenv()` scattered at module tops in several files; `news_researcher`, `search_client`, `google_grounding_client` etc. — harmless but inconsistent.

---

## 5. scripts/ triage

**KEEP** (referenced by orchestrators/UI/tests/AGENTS.md): `run_arbitration_pass.py` (fix BASE_DIR), `run_nightly_intraday_stats.py`, `generate_edge_universe.py`, `kill_port_8050.py`, `setup_tv_profile.py`, `launchers/llm_watchdog.py`, `mail/inspect_emails.py`, `maintenance/archive_repo_data.py`, `maintenance/epoch_snapshot.py` + `epoch_reset.py`, `maintenance/flag_bad_price_suggestions.py`, `maintenance/prune_logs.py`, `ml/build_state_response.py`, `eval/score_reports.py` + `eval/validate_report.py`, `triage/{retriage_datawindows, validate_trigger_gaps, watch_triggers}.py`, `research/replay_runaway_rules.py`, `research/replay_data_window_filter.py`, `research/regenerate_news.py`, `research/{pead_study, move_postmortem, eps_surprise_backfill}.py`, `research/{test_llm_code_interpreter, test_vision_chart, test_vision_targeted_levels, test_candlestick_patterns_plugin, test_order_flow_plugin}.py`, `dev/{download_qwen38, download_latest_qwen}.py`, `replay_llm.py`, `replay_verify.py`, `veto_audit.py`, `repair_intraday_exit_r.py` (borderline — archive after confirmed run).

**ARCHIVE** (one-off/completed work): `build_pages.py`, `reaudit_geometry.py`, `rescrape_and_retriage.py`, `veto_outcomes.py`, `triage/cap_alert_convictions.py`, `research/{pead_location_study, insider_cluster_study}.py`, `research/run_meta_deep_research.py`, `research/run_reversal_batch.py`, `research/{count_timeouts, verify_extraction, inspect_tv_options_dom}.py`, `research/{test_dashboard_reconstruction, test_error_and_sandbox_loop, test_full_regression, test_ponytail_pm_audit_pipeline}.py`, `dev/{fix_profiles, diag_profile, organize_raw_tickers, test_tool_execution, test_tv_options}.py`.

**DELETE** (dead/scratch/superseded): `check_active_jobs_10.py`, `check_desk_scoring.py`, `check_jobs.py`, `check_scoring.py`, `check_suggestions.py`, `check_watch_targets_10.py`, `patch_copilot_context.py`, `patch_research_bundle.py`, `sync_db_triage.py`, `sync_reports_to_jobs.py`, `test_cat_validation.py`, `research/scratch_run_swing_research.py`, `research/{test_fetch_prior_research, test_fetch_prior_research_dispatch, test_ponytail_finance_prompt}.py`, `research/inspect_pine_plots.py`, `dev/{analyze_chart, chart_layout, inspect_dates_popup_html, inspect_tv_dates_menu, test_meta_vision, test_vision_recognition}.py`, root: `=`, `desktop.ini`, `_test_script_0.js`, `scratch_test_ui.py`, `scratch_test_flow_page.py`, `forward_log.py`.

---

## 6. Caveats & environment notes

- **Git history secrets verified clean:** `git log --all --oneline -- service_account.json .env` returned empty — neither file was ever committed.
- **Local Python venv note:** `/Volumes/Stock/.venv` is a Windows virtualenv (`Scripts/python.exe` from `D:\My-Projects\Stock`). On macOS, AST/syntax/unit-import checks can run with `/opt/homebrew/bin/python3.12`, while the full `pytest` suite runs on the Windows machine, a macOS venv, or GitHub Actions CI (once Bug #7 in `pyproject.toml` is fixed).
- Env-flagged features (`TRIGGERS_ENABLED`, `RESPONSE_MODEL_ENABLED`, `RANK_MODEL_ENABLED`) could be set in deployment env outside the repo.
- Legacy `RESEARCH_ENGINE="legacy"` engine (`arbitration.py` / `output_writer.py`) is still called by `POST /api/research/arbitrate/{ticker}` and 4 test files — keep until deliberately migrated.
- `scripts/` caller checks were `src/`-scoped; a few smallest modules could still have external callers.
- Not fully audited: ~25 files in `src/tracking/` internals (`agent_trader`, `alert_setups`, `book_scorecard`, `catalyst_ledger`, `counterfactual`, `decision_log`, `earnings_drift_scan`, `entry_risk_alerts`, `explore_arm`, `income_digest`, `intraday_stats`, `log_pruner`, `macro_calendar`, `market_stress`, `ops_alerts`, `option_quote_log`, `options_history_manager`, `position_targets`, `regime_lane`, `research_scorecard`, `risk_snapshot`, `sheets_tracker`, `spread_check`, `ticket_paper`, `trust_report`, `universe_sweep`, `zone_ledger`) — all confirmed to have live callers, internals not deeply read.

---

## 7. Verified Execution Batches

### Batch 1 — Pure Bug Fixes (0 file deletions, surgical & safe)

1. **`src/screener/schwab_pre_move_scan.py`**: fix `p.get(...)` + right dict keys (`priority_score`, `lane`); wrap `set_screener_busy(False)` in `try/finally`; read `CONTINUOUS_MIN_CONVICTION` dynamically; guard module-level `logging.basicConfig`.
2. **`src/screener/continuous_screener_daemon.py` + `run_continuous_screener.py`**: change `market_hours_only` default to `Optional[bool] = None` (both factory and CLI) so `config.SCREENER_MARKET_HOURS_ONLY` isn't clobbered.
3. **`run_swing_research.py`**: cross-platform `_ProfileLock` (`msvcrt` on Windows, `fcntl.flock` on POSIX).
4. **`src/tracking/alert_evaluator.py` + `src/tracking/position_monitor.py`**: safe `score_raw` / `rvol` parsing and fail-closed `None`-safe comparisons in `evaluate_risk_vetoes`.
5. **`src/tracking/level_engine.py`**: remove the 3 hardcoded `GOOGL -> 355.0` fallback branches in `restore_demoted_trigger`.
6. **`src/logic/deep_research/arbitration.py` + `pass2.py` + `scripts/run_arbitration_pass.py`**: write `{ticker}_watch_levels.json` *after* all fields/tickets are populated; replace hardcoded `D:\My-Projects\Stock` with `Path(__file__).resolve().parents[1]`; add missing `Dict, Any` / `Optional` imports.
7. **`src/logic/deep_research/pipeline.py` + `context_builder.py` + `run_deep_research.py`**: wire `{options_block}` into `build_user_prompt` and pass `darkpool_block=ctx.darkpool_block`; add `--local` and thread `force_local`.
8. **`run_market_orchestrator.py`**: add `now_mt.weekday() < 5` to the 14:30 MT EOD block.
9. **`src/ui/app.py`**: restrict CORS `allow_origin_regex` to loopback instead of `r"^https?://.*"`.
10. **`pyproject.toml` + `src/tracking/position_state.py` + `src/clients/news_client.py` + `src/data/backfill_alerts.py` + `src/data/backfill_news.py` + `src/logic/deterministic_cascade.py`**: fix missing `README.md` metadata, `rec["net_pnl"]` assignment before close log, Finnhub-before-Alpaca key check, `dry_run` loop termination, `--date` arg parsing, module-level `basicConfig`.

### Batch 2 — Dead-Code & Script Cleanup (requires explicit confirmation per `AGENTS.md`)

- Delete verified-dead modules/functions/scratch files (excluding `arbitration.py`/`output_writer.py` and `auto_alerts`).
- Move one-off scripts in Section 5 ARCHIVE to `scripts/archive/` or delete the DELETE list upon confirmation.

### Batch 3 — Structural & Perf Consolidation

- Shared `_safe_float`, TA-Lib math dedupe, HTF single-pass, once-per-process SQLite schema init, strip `market_tide["candles"]` from 3s backend snapshot, cache `_is_held_in_portfolio` per batch run.
- Update `requirements.txt` and `AGENTS.md`.
