import os
from pathlib import Path

# pyrefly: ignore [missing-import]
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
LOGS_DIR = BASE_DIR / "logs"
# First signal date the record views count. Rows before it came from a pipeline with known defects
# (wrong TradingView listings, fees, old R:R floors) and stay in the DB for reference only.
RECORD_EPOCH = os.getenv("RECORD_EPOCH", "2026-11-02")


def research_watch_db_path() -> Path:
    """Path of the shared cockpit/watch database.

    STOCK_DB_PATH overrides it. The override exists so that a test run cannot write into trading
    data -- and the override has to live here, not in a consumer, because six modules used to build
    the path inline as `config.BASE_DIR / "data" / "research_watch.db"`. Patching one module's
    DB_PATH left the other five pointing at production, which is how a full pytest run came to
    mutate data/research_watch.db while every test passed.
    """
    override = os.getenv("STOCK_DB_PATH")
    return Path(override) if override else (BASE_DIR / "data" / "research_watch.db")


def alerts_db_path() -> Path:
    """Path of the alerts / intraday-signals database. ALERT_DB_PATH overrides it."""
    override = os.getenv("ALERT_DB_PATH")
    return Path(override) if override else (BASE_DIR / "data" / "trading_alerts.db")


def get_python_exe() -> str:
    """Return absolute path to virtual environment python executable (macOS + Windows)."""
    import sys

    win_py = BASE_DIR / ".venv" / "Scripts" / "python.exe"
    nix_py = BASE_DIR / ".venv" / "bin" / "python"
    if win_py.exists():
        return str(win_py)
    if nix_py.exists():
        return str(nix_py)
    return sys.executable

# Parallel.ai API
PARALLEL_API_KEY = os.getenv("PARALLEL_API_KEY", "")

# Gmail Credentials
GMAIL_EMAIL = os.getenv("GMAIL_EMAIL", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")

# TradingView Email Settings
SENDER_EMAIL = os.getenv("SENDER_EMAIL", "noreply@tradingview.com")

# Google Sheets Settings
GOOGLE_SHEET_NAME = os.getenv("GOOGLE_SHEET_NAME", "TradingView Alerts Tracker")
GOOGLE_TRADES_SHEET_NAME = os.getenv("GOOGLE_TRADES_SHEET_NAME", "TradingView Trades Tracker")
GOOGLE_SWING_SPX_SHEET_NAME = os.getenv("GOOGLE_SWING_SPX_SHEET_NAME", "SWING-SPX")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "")  # Can be empty, will fallback to name search
SERVICE_ACCOUNT_FILE = os.getenv("SERVICE_ACCOUNT_FILE", str(BASE_DIR / "service_account.json"))
SPX_CONSTITUENTS_CSV = BASE_DIR / "EveryDay" / "SPX-constituents.csv"

# Script Mode Settings
LOOP_MODE = os.getenv("LOOP_MODE", "false").lower() in ("true", "1", "yes")
POLLING_INTERVAL = int(os.getenv("POLLING_INTERVAL", "60"))

# Log retention & pruning settings (keep last 10 days, safe archive mode)
LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", "10"))
LOG_PRUNE_ACTION = os.getenv("LOG_PRUNE_ACTION", "archive").strip().lower()
LOG_PRUNE_INTERVAL_HOURS = int(os.getenv("LOG_PRUNE_INTERVAL_HOURS", "24"))
LOG_MAX_ROOT_MB = float(os.getenv("LOG_MAX_ROOT_MB", "20.0"))

# Level engine (plan/no-lost-movers.md, A4): one alert per (ticker, level, day),
# and an N-minute cooldown between same-level alerts so a flickering quote cannot
# re-fire the same cross. Per-day dedupe is durable (watch_alerts COUNT); the
# cooldown is the in-process guard between polls.
LEVEL_ALERT_COOLDOWN_MIN = int(os.getenv("LEVEL_ALERT_COOLDOWN_MIN", "15"))

# LLM Configuration
MIN_CONVICTON_FOR_DEEP_RESEARCH = int(os.getenv("MIN_CONVICTON_FOR_DEEP_RESEARCH", "5"))
# Reversion-mode candidates are conviction-gated on the Rev Zone score itself
# (Z1 threshold = 7, matching revanth-screener.pine's own "Rev Zone Long >= 7"
# convention), NOT the Buy/Sell trend score — see MIN_CONVICTON_FOR_DEEP_RESEARCH.
MIN_REV_ZONE_FOR_DEEP_RESEARCH = float(os.getenv("MIN_REV_ZONE_FOR_DEEP_RESEARCH", "7"))
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "8192"))
# LLM_LOCAL_CONCURRENCY: how many concurrent requests the local llama-server can
# serve. MUST match the server's --parallel flag (start_llm_server.bat, the
# watchdog, and the orchestrator all launch --parallel 4 with -c 32768 ->
# 8192 tokens/slot). The enrichment pool (the only stage that hits the local LLM)
# is capped at this so we never oversubscribe the GPU server. The triage prompt is
# ~6218 tokens, so per-slot context MUST exceed that (8192/slot) or llama-server
# returns HTTP 400 and the ticker falls back to deterministic with no LLM screen.
# Raise --parallel AND -c AND this together if VRAM headroom allows; if you drop
# to --parallel 3 you MUST also drop -c to ~24000 (8000/slot) and set this to 3.
LLM_LOCAL_CONCURRENCY = int(os.getenv("LLM_LOCAL_CONCURRENCY", "4"))
# LLM_TRIAGE_MAX_TOKENS: output budget for attempt 1 of the local triage ladder
# (attempts 2/3 use 2x/4x of this). Small by design — the triage JSON is tiny.
LLM_TRIAGE_MAX_TOKENS = int(os.getenv("LLM_TRIAGE_MAX_TOKENS", "2048"))

# Deep-research selection / enrichment tuning.
# DEEP_RESEARCH_CAP: cap on candidate segregation and research ingestion (0 = UNCAPPED).
# All eligible candidates are processed rather than deferred.
# DEEP_RESEARCH_FULL_CAP: 0 = UNCAPPED. Full tier runs for every eligible candidate in rank order.
# Dedicated slots (1 FULL slot, 1 MID slot) govern concurrency safely.
DEEP_RESEARCH_CAP = int(os.getenv("DEEP_RESEARCH_CAP", "0"))
DEEP_RESEARCH_FULL_CAP = int(os.getenv("DEEP_RESEARCH_FULL_CAP", "0"))
MID_MAX_TOOL_ROUNDS = int(os.getenv("MID_MAX_TOOL_ROUNDS", "4"))
# ENRICH_TOP_N: optional cap on how many send-eligible tickers receive the local
# Qwen enrichment. 0 (the default) = NO CAP, enrich every eligible name.
# Uncapped is the right default because nothing in that pass costs money or burns a
# hard quota: Qwen is local, Finnhub news is 60/min, earnings is yfinance. The two
# quota-bound clients (Alpha Vantage 25/day, Adanos monthly) were already moved to
# the paid pass in deep_research.py. The only cost of enriching all ~127 survivors
# is wall-clock at LLM_LOCAL_CONCURRENCY, and a local read on a name the
# deterministic rank would have buried is exactly where an unexpected candidate
# surfaces. Set a positive value to restore a cap if the GPU box is the bottleneck.
ENRICH_TOP_N = int(os.getenv("ENRICH_TOP_N", "0"))

# Exploration arm: gate-blocked names with a complete plan, sampled at random (seeded by date) and sent through
# paid deep research with the pre-gates bypassed, so we can measure what the gates and the judge are worth.
EXPLORE_SAMPLE_N = int(os.getenv("EXPLORE_SAMPLE_N", "10"))
# TIER_A_MIN_EV_R: minimum expected-value ratio (ev_r) a ticker must clear to be
# eligible for deep research, even if it is a deterministic PASS. Prevents
# thin-EV names (e.g. ev_r < 0.05) from crowding out high-EV names.
TIER_A_MIN_EV_R = float(os.getenv("TIER_A_MIN_EV_R", "0.05"))

# NVIDIA free model (used for the remote rescue attempt in local research).
# The user provisions a working free NVIDIA model via NVDIA_FREE_MODEL in .env;
# falls back to the project's documented default if unset.
NVDIA_FREE_MODEL = os.getenv("NVDIA_FREE_MODEL", "z-ai/glm-5.2")

# Output-token budget for the REMOTE rescue attempt (NVIDIA GLM / OpenRouter).
# Remote models don't hit the local thinking-truncation bug, so we allow a large
# budget (default 120k) so long triage prompts get a full, untruncated answer.
LLM_MAX_TOKENS_REMOTE = int(os.getenv("LLM_MAX_TOKENS_REMOTE", "120000"))

# Live position monitoring (data/positions.json state + per-ticker poll threads)
POSITION_POLL_INTERVAL = int(os.getenv("POSITION_POLL_INTERVAL", "60"))

# Market Hours Settings (Mountain Time)
# Regular Trading Hours: 7:30 AM MT - 2:00 PM MT (9:30 AM ET - 4:00 PM ET)
# Orchestrator warm-up begins at 7:15 AM MT (9:15 AM ET) and settles at 2:30 PM MT (4:30 PM ET)
MARKET_OPEN_HOUR = int(os.getenv("MARKET_OPEN_HOUR", "7"))
MARKET_OPEN_MINUTE = int(os.getenv("MARKET_OPEN_MINUTE", "15"))
MARKET_CLOSE_HOUR = int(os.getenv("MARKET_CLOSE_HOUR", "14"))  # 2:30 PM MT (4:30 PM ET)
MARKET_CLOSE_MINUTE = int(os.getenv("MARKET_CLOSE_MINUTE", "30"))

# Continuous screener scheduling (single source of truth).
# When True, the autonomous screener only runs scan cycles inside market hours and
# idles (60s wake-checks, no API calls) otherwise — including weekends. This stops it
# burning Schwab/Tastytrade rate limits on flat weekend data. Set False in .env to run 24/7.
# A per-process --market-hours-only CLI flag can still override this for one-off runs.
SCREENER_MARKET_HOURS_ONLY = os.getenv("SCREENER_MARKET_HOURS_ONLY", "true").lower() in ("1", "true", "yes")

# Earnings blackout gate window in calendar days (default 5 days).
# Excludes tickers reporting earnings within 5 days to preserve pre-earnings runway.
SCREENER_EARNINGS_BLACKOUT_DAYS = int(os.getenv("SCREENER_EARNINGS_BLACKOUT_DAYS", "5"))

# DISPLAY-ONLY. Retired as a dispatch gate on the measured result: over 348,879 replayed screener
# bars, the MEDIUM_PRIORITY band it selects measures -0.063R era-stable and MEDIUM-without-PB
# -0.164R era-stable; HIGH_PRIORITY's +0.417R is 99% PB with a -1R median and a 16.7% win rate, so
# it is a proxy-R:R payoff artifact rather than tier skill. Autonomous eligibility is now the PB
# funnel (long side) in continuous_screener_daemon and schwab_pre_move_scan. Kept so the legacy
# score still has a reference scale in the UI. Set via CONTINUOUS_MIN_CONVICTION in .env.
SCREENER_MIN_CONVICTION = float(os.getenv("CONTINUOUS_MIN_CONVICTION", "60.0"))

# Level-validation gate (src/logic/level_validation.py).
# LEVEL_RR_FLOOR: minimum planned R:R from zone midpoint (default 1.5;
#   measured evidence favours 2.0 — set via LEVEL_RR_FLOOR=2.0).
LEVEL_RR_FLOOR = float(os.getenv("LEVEL_RR_FLOOR", "1.5"))
# LEVEL_ATR_STOP_MIN: minimum stop distance from zone midpoint in ATR units
#   (default 1.0 — direct fix for 2.45%-median tight stops).
LEVEL_ATR_STOP_MIN = float(os.getenv("LEVEL_ATR_STOP_MIN", "1.0"))
# LEVEL_PINE_DRIFT_ATR: flag Pine drift when LLM levels differ from Pine
#   Long Entry Zone Bot/Top, Long Stop Loss or Long Target by more than
#   this many ATR (default 2.0).
LEVEL_PINE_DRIFT_ATR = float(os.getenv("LEVEL_PINE_DRIFT_ATR", "2.0"))


def validate_config():
    """Validates that the essential config variables are set."""
    missing = []
    if not GMAIL_EMAIL:
        missing.append("GMAIL_EMAIL")
    if not GMAIL_APP_PASSWORD:
        missing.append("GMAIL_APP_PASSWORD")

    if not os.path.exists(SERVICE_ACCOUNT_FILE):
        # We don't fail immediately, but warn the user or provide a setup guide.
        pass

    if missing:
        raise ValueError(f"Missing required environment variables in .env: {', '.join(missing)}")
