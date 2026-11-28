import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, Optional, Iterable, List

from playwright.sync_api import sync_playwright

from src import config

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# TradingView chart controls. These exact selectors are the ones proven to work in
# data-windows/scripts/tv_export.py; do not "simplify" them.
MENU_BTN = 'button[data-name="save-load-menu"]'
DL_ITEM = 'text=/Download chart data/i'
DL_BTN = 'button[data-qa-id="download-btn"]'
GOTO_BTN = 'button[data-name="go-to-date"]'
GOTO_START = 'input[data-name="start-date-range"]'
GOTO_END = 'input[data-name="end-date-range"]'
GOTO_SUBMIT = 'button[data-name="submit-button"]'
MOVE_RIGHT_BTN = 'div.control-bar__btn--move-right'
ZOOM_OUT_BTN = 'div.control-bar__btn--zoom-out'
MOVE_RIGHT_TIMES = 4
ZOOM_OUT_TIMES = 3

# MEASURED: this does NOT control how many rows the CSV contains. TradingView
# exports whatever it has LOADED, which is 300 daily bars, and 35d vs 90d were
# verified byte-identical - 300 rows both times, all 14 indicator fields equal.
# Depth only changes once the range reaches past the loaded window (the corpus
# builder asks for 2017 and gets ~2400 rows).
#
# So for live use this is really a SCREENSHOT ZOOM setting: it sets the visible
# range the zoomed image is taken from. 90d ~= 63 candles, which stays legible
# per-bar while still showing swing structure; 30d ~= 21 candles loses the
# structure for no gain, since any shorter window can be sliced out of the same
# CSV in pandas for free.
#
# 300 rows also clears the 260-bar floor the indicator's 250-bar z-scores need,
# so the live pull never has to go deeper.
DEFAULT_LOOKBACK_DAYS = 90
SETTLE_SECONDS = 6.0     # let the new range load and the indicator recompute
_US_TICKER = re.compile(r"^[A-Z]{1,5}([.-][A-Z])?$")
_NOT_EQUITY = {"SPX", "NDX", "DJI", "VIX", "RUT", "COMP"}


def tv_symbol(symbol: str) -> str:
    """Exchange-qualified chart symbol. A bare ticker lets TradingView pick a listing: HAL opened a 4725 chart (real
    close 34.84), DOW an index, PPL and EG other listings. BATS is the feed the full_v4_av2 corpus was scraped on."""
    s = (symbol or "").strip().upper()
    return f"BATS:{s}" if _US_TICKER.match(s) and s not in _NOT_EQUITY else s


def profile_tv_session_state(profile_dir: Path) -> str:
    """``'in'`` / ``'out'`` / ``'unknown'`` for this EXISTING Chrome profile.

    The saved chart layout (``TV_CHART_URL``, default ``chart/jPAQSlZC/``) is
    private to the account that created it. A signed-out profile is served
    TradingView's "Can't open this chart layout" page — no canvas at all — so
    every scrape on that profile dies on the canvas wait. Measured 2026-10-13:
    of the six existing ``tv_chrome_profile*`` dirs only ``_1`` and ``_2`` carry
    a session, which is exactly the intermittent "Scrape failed for <TICKER>"
    pattern (workers land on a signed-out profile and fail).

    Cookie values are DPAPI-encrypted, but the host/name rows are plaintext, so
    the presence of a ``sessionid`` row is a reliable read-only probe. The live
    Cookies DB is locked by Chrome, so it is copied (with its WAL) to a scratch
    file first.

    ``'unknown'`` is the honest answer when the file cannot be read at all: a
    browser still running on that profile locks it, and every killed scrape
    leaves such a browser behind for a while. Calling that "signed out" makes a
    good profile unusable and pushes the job onto a broken one, so it is never
    read as a confident "out".
    """
    profile_dir = Path(profile_dir)
    for rel in ("Default/Network/Cookies", "Default/Cookies"):
        live = profile_dir / rel
        if not live.exists():
            continue
        try:
            scratch = Path(tempfile.mkdtemp(prefix="tv_cookie_probe_")) / live.name
            shutil.copyfile(live, scratch)
            for suffix in ("-wal", "-shm", "-journal"):
                side = live.with_name(live.name + suffix)
                if side.exists():
                    shutil.copyfile(side, scratch.with_name(scratch.name + suffix))
            conn = sqlite3.connect(str(scratch))
            try:
                row = conn.execute(
                    "SELECT 1 FROM cookies "
                    "WHERE host_key LIKE '%tradingview%' AND name = 'sessionid' LIMIT 1"
                ).fetchone()
            finally:
                conn.close()
            return "in" if row else "out"
        except Exception:
            return "unknown"
    return "unknown"


def profile_has_tv_session(profile_dir: Path) -> bool:
    """True only when a TradingView login session is positively found."""
    return profile_tv_session_state(profile_dir) == "in"


def signed_in_profiles(names: Optional[Iterable[str]] = None) -> List[str]:
    """Existing ``tv_chrome_profile*`` names that are signed into TradingView.

    ``names`` defaults to every existing profile in ``BASE_DIR``. Nothing is
    ever created here: these are the profiles already on disk.
    """
    if names is None:
        names = sorted(p.name for p in config.BASE_DIR.glob("tv_chrome_profile*") if p.is_dir())
    return [n for n in names if profile_has_tv_session(config.BASE_DIR / n)]


def usable_profiles(names: Optional[Iterable[str]] = None) -> List[str]:
    """Existing profiles that are NOT known signed-out.

    A worker must never be handed a profile that is provably signed out — its
    scrape fails. Sign-in proven ("in") and unprovable ("unknown": a live browser
    locks the Cookies DB) are both usable; provably signed-out is not.
    """
    if names is None:
        names = sorted(p.name for p in config.BASE_DIR.glob("tv_chrome_profile*") if p.is_dir())
    keep = set()
    for n in names:
        if profile_tv_session_state(config.BASE_DIR / n) in ("in", "unknown"):
            keep.add(n)
    return [n for n in names if n in keep]


def rank_profiles_signed_in_first(names: List[str]) -> List[str]:
    """The same existing profiles: signed-in, then unprovable, then signed-out."""
    keep_in, unknown, out = [], [], []
    for n in names:
        state = profile_tv_session_state(config.BASE_DIR / n)
        (keep_in if state == "in" else unknown if state == "unknown" else out).append(n)
    return keep_in + unknown + out


def is_profile_locked(profile_name_or_dir: Any) -> bool:
    """Check if any active OS process has this Chrome profile open."""
    import psutil
    p_name = Path(profile_name_or_dir).name
    for proc in psutil.process_iter(['name', 'cmdline']):
        try:
            if 'chrome' in (proc.name() or '').lower():
                cmd = ' '.join(proc.cmdline() or [])
                if p_name in cmd:
                    return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return False


def clean_stale_singleton_locks(profile_dir: Any) -> None:
    """Safely unlink singleton lock files ONLY if no active browser process is using the profile."""
    p_dir = Path(profile_dir)
    if not p_dir.exists() or is_profile_locked(p_dir.name):
        return
    for item in p_dir.rglob("*"):
        if item.is_file() and item.name.upper() in ("SINGLETONLOCK", "SINGLETONCOOKIE", "SINGLETONSOCKET", "LOCKFILE", "LOCK"):
            try:
                item.unlink()
            except Exception:
                pass


def _copy_tree_files(src_dir: Path, dst_dir: Path) -> None:
    if not src_dir.exists():
        return
    for item in src_dir.rglob("*"):
        rel = item.relative_to(src_dir)
        target = dst_dir / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
            except Exception:
                pass


def sync_session_to_signed_out(source_dir: Any = None) -> List[str]:
    """Spread the TradingView login session to every existing profile that lacks one.

    The saved chart layout is private to the TradingView account, so every worker
    profile needs the same ``sessionid`` cookie. Copies the session state —
    Cookies DB, DPAPI ``Local State`` (the cookie decryption key), network state,
    Local/Session Storage, IndexedDB, and Preferences — from one signed-in profile
    into each EXISTING profile that is provably signed out (or never launched) and
    not currently running. Signed-in profiles and unprovable ones with a Cookies
    DB (possibly in use) are left untouched.

    Returns the names of the profiles that ended up signed in. Returns ``[]`` when
    no signed-in source exists — that case needs a manual TradingView login on one
    profile first.
    """
    existing = sorted(p for p in config.BASE_DIR.glob("tv_chrome_profile*") if p.is_dir())
    if source_dir is None:
        sources = [p for p in existing if profile_tv_session_state(p) == "in"]
        if not sources:
            return []
        source_dir = sources[0]
    source_dir = Path(source_dir)
    src_cookies = source_dir / "Default" / "Network" / "Cookies"
    if not src_cookies.exists():
        return []

    synced = []
    for dst in existing:
        if dst == source_dir or is_profile_locked(dst):
            continue
        state = profile_tv_session_state(dst)
        has_db = (dst / "Default" / "Network" / "Cookies").exists() or (dst / "Default" / "Cookies").exists()
        if state == "in" or (state == "unknown" and has_db):
            continue

        clean_stale_singleton_locks(dst)

        ls_src = source_dir / "Local State"
        if ls_src.exists():
            try:
                shutil.copy2(ls_src, dst / "Local State")
            except Exception:
                pass

        c_dst = dst / "Default" / "Network" / "Cookies"
        c_dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src_cookies, c_dst)
        except Exception:
            continue
        for suffix in ("-wal", "-journal", "-shm"):
            side_dst = c_dst.with_name(c_dst.name + suffix)
            if side_dst.exists():
                try:
                    side_dst.unlink()
                except Exception:
                    pass
            side_src = src_cookies.with_name(src_cookies.name + suffix)
            if side_src.exists():
                try:
                    shutil.copy2(side_src, side_dst)
                except Exception:
                    pass

        net_src = source_dir / "Default" / "Network"
        net_dst = dst / "Default" / "Network"
        for net_file in ("Network Persistent State", "TransportSecurity"):
            nf = net_src / net_file
            if nf.exists():
                try:
                    shutil.copy2(nf, net_dst / net_file)
                except Exception:
                    pass

        for folder in ("Local Storage", "IndexedDB", "Session Storage"):
            _copy_tree_files(source_dir / "Default" / folder, dst / "Default" / folder)

        for pref in ("Preferences", "Secure Preferences"):
            pf = source_dir / "Default" / pref
            if pf.exists():
                try:
                    shutil.copy2(pf, dst / "Default" / pref)
                except Exception:
                    pass

        if profile_tv_session_state(dst) == "in":
            synced.append(dst.name)
    return synced


class TVScraper:
    def __init__(self, worker_id: int = None, target_date: str = None, chrome_profile: str = None, headless: bool = True):
        env_chart = (os.getenv("TV_CHART_URL") or "").strip()
        if not env_chart or env_chart.rstrip("/") in ("https://www.tradingview.com/chart", "http://www.tradingview.com/chart"):
            self.chart_url = "https://www.tradingview.com/chart/jPAQSlZC/"
        else:
            self.chart_url = env_chart if env_chart.endswith("/") else (env_chart + "/")

        env_plain = (os.getenv("TV_PLAIN_CHART_URL") or "").strip()
        if not env_plain or env_plain.rstrip("/") in ("https://www.tradingview.com/chart", "http://www.tradingview.com/chart"):
            self.plain_chart_url = "https://www.tradingview.com/chart/92oElFWJ/"
        else:
            self.plain_chart_url = env_plain if env_plain.endswith("/") else (env_plain + "/")
        self.headless = headless if headless is not None else os.getenv("HEADLESS_SCRAPE", "1").lower() in ("1", "true", "yes")
        # Store Chrome profile locally or read from TV_CHROME_PROFILE_DIR
        env_profile = os.getenv("TV_CHROME_PROFILE_DIR")
        if env_profile and os.path.exists(env_profile):
            self.user_data_dir = env_profile
        elif chrome_profile:
            self.user_data_dir = str(config.BASE_DIR / chrome_profile)
        elif worker_id is not None:
            signed = signed_in_profiles()
            if signed:
                chosen = signed[(worker_id - 1) % len(signed)]
                self.user_data_dir = str(config.BASE_DIR / chosen)
            else:
                self.user_data_dir = str(config.BASE_DIR / f"tv_chrome_profile_{worker_id}")
        else:
            # No profile assigned: use an existing one that is actually signed
            # into TradingView, because the saved layout needs a session.
            signed = signed_in_profiles()
            self.user_data_dir = str(config.BASE_DIR / (signed[0] if signed else "tv_chrome_profile_1"))

        # Create a date-specific subfolder for today's screenshots
        today_str = target_date or datetime.now().strftime("%Y-%m-%d")
        self.screenshots_dir = config.BASE_DIR / "data" / "raw" / today_str
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

        # Clean stale Singleton lock files safely ONLY if no live browser owns the profile
        clean_stale_singleton_locks(self.user_data_dir)

    def _pan_zoom_chart(self, page, move_right: int = MOVE_RIGHT_TIMES,
                        zoom_out: int = ZOOM_OUT_TIMES):
        # Scroll the chart forward (into future / projection space) and zoom out
        # so the captured view shows more context. Two equivalent input paths
        # (same as a human): click the chart control-bar button, or use the
        # keyboard shortcut (ArrowRight to pan right, Ctrl+ArrowDown to zoom
        # out). The control bar can be lazy-rendered, so we make sure the
        # button is visible (hover) before clicking.
        def _click_btn(selector, times):
            btn = page.query_selector(selector)
            if btn is None:
                return False
            box = btn.bounding_box()
            if box is None:
                return False
            cx = box["x"] + box["width"] / 2
            cy = box["y"] + box["height"] / 2
            try:
                page.mouse.move(cx, cy)
                page.wait_for_selector(selector, state="visible", timeout=5000)
            except Exception:
                pass
            for _ in range(times):
                try:
                    page.mouse.click(cx, cy)
                except Exception:
                    return False
                time.sleep(0.15)
            return True

        if not _click_btn(MOVE_RIGHT_BTN, move_right):
            logger.warning("move-right button unavailable; using ArrowRight key")
            for _ in range(move_right):
                page.keyboard.press("ArrowRight")
                time.sleep(0.15)

        if not _click_btn(ZOOM_OUT_BTN, zoom_out):
            logger.warning("zoom-out button unavailable; using Ctrl+ArrowDown key")
            for _ in range(zoom_out):
                page.keyboard.press("Control+ArrowDown")
                time.sleep(0.15)

        # Clear the crosshair. Escape dismisses any lingering tooltips/menus/crosshairs.
        # We move the mouse out of the main chart area and press Escape.
        vp = page.viewport_size or {"width": 1920, "height": 1080}
        page.mouse.move(vp["width"] - 1, vp["height"] // 2)
        time.sleep(0.5)
        page.keyboard.press("Escape")
        time.sleep(1.0)

    def _raise_no_canvas(self, symbol: str, err: Exception, error_screenshot: Path) -> None:
        """Fail loudly and diagnosably when the chart never renders.

        The saved layout is private to the TradingView account, so a signed-out
        profile is served the "Can't open this chart layout" page (no canvas)
        and the raw Playwright timeout says nothing about why. Name the profile
        and its sign-in state, and point at the screenshot that proves it.
        """
        profile = Path(self.user_data_dir).name
        state = profile_tv_session_state(self.user_data_dir)
        if state == "out":
            reason = (
                f"profile '{profile}' is NOT signed into TradingView, so the private "
                f"saved layout cannot open"
            )
        elif state == "unknown" or is_profile_locked(profile):
            reason = (
                f"profile '{profile}' was locked by another running browser process "
                f"(concurrent scrape collision) or Cookies DB was unreadable"
            )
        else:
            reason = f"layout {self.chart_url} did not render for profile '{profile}'"
        raise RuntimeError(
            f"{symbol}: no chart canvas — {reason}. Screenshot: {error_screenshot}"
        ) from err

    def capture_normal_chart(self, symbol: str) -> Dict[str, str]:
        """
        Scrapes a standard TradingView daily candlestick chart with the Rev layout
        at https://www.tradingview.com/chart/jPAQSlZC/?symbol={symbol}&interval=D
        Saves:
        {safe_symbol}_chart.png
        """
        safe_symbol = symbol.split(":")[-1].strip().upper()
        ticker_dir = self.screenshots_dir / safe_symbol
        ticker_dir.mkdir(parents=True, exist_ok=True)
        chart_path = ticker_dir / f"{safe_symbol}_chart.png"

        logger.info(f"Scraping normal TradingView chart for {safe_symbol}...")
        clean_stale_singleton_locks(self.user_data_dir)

        with sync_playwright() as p:
            context = None
            try:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=self.user_data_dir,
                    headless=self.headless,
                    viewport={"width": 1920, "height": 1080},
                    args=["--disable-blink-features=AutomationControlled"],
                )
            except Exception as launch_err:
                avail_profs = [
                    pr for pr in signed_in_profiles()
                    if pr != Path(self.user_data_dir).name
                ]
                for alt in avail_profs:
                    try:
                        context = p.chromium.launch_persistent_context(
                            user_data_dir=str(config.BASE_DIR / alt),
                            headless=self.headless,
                            viewport={"width": 1920, "height": 1080},
                            args=["--disable-blink-features=AutomationControlled"],
                        )
                        if context:
                            break
                    except Exception:
                        pass
                if not context:
                    raise launch_err

            page = context.new_page()
            sep = "&" if "?" in self.chart_url else "?"
            url = f"{self.chart_url}{sep}symbol={tv_symbol(safe_symbol)}&interval=D"
            logger.info(f"Navigating to normal chart: {url}")
            try:
                page.goto(url, wait_until="commit", timeout=30000)
            except Exception as e_goto:
                logger.warning(f"Normal chart navigation notice: {e_goto}")
            try:
                page.wait_for_selector("canvas", timeout=25000)
            except Exception as e_canvas:
                error_screenshot = self.screenshots_dir / f"{safe_symbol}_error.png"
                try:
                    page.screenshot(path=str(error_screenshot))
                except Exception:
                    pass
                try:
                    context.close()
                except Exception:
                    pass
                self._raise_no_canvas(safe_symbol, e_canvas, error_screenshot)
            time.sleep(4.0)

            try:
                page.keyboard.press("Escape")
                time.sleep(0.3)
                page.keyboard.press("Escape")
            except Exception:
                pass

            page.screenshot(path=str(chart_path))
            logger.info(f"✅ Saved normal chart screenshot to {chart_path}")
            context.close()
            return {"chart_path": str(chart_path), "symbol": safe_symbol}

    def capture_ticker(self, symbol: str, lookback_days: int = DEFAULT_LOOKBACK_DAYS,
                       settle_s: float = SETTLE_SECONDS):
        """
        Navigates to the chart for the symbol and captures:
        1. {symbol}_chart.png      — Full 1Y daily view
        2. {symbol}_datawindow.json — Today's indicator values from Data Window
        3. {symbol}_chart_zoom.png  — Zoomed-in daily view with future offset
        """
        logger.info(f"Starting Playwright to capture screenshots for {symbol}...")

        clean_stale_singleton_locks(self.user_data_dir)

        with sync_playwright() as p:
            context = None
            launch_args = ["--disable-blink-features=AutomationControlled"]
            if self.headless:
                launch_args.extend(["--enable-webgl", "--use-gl=angle"])

            try:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=self.user_data_dir,
                    headless=self.headless,
                    viewport={"width": 1920, "height": 1080},
                    args=launch_args,
                )
            except Exception as launch_err:
                err_msg = str(launch_err).lower()
                if "already in use" in err_msg or "existing browser session" in err_msg:
                    avail_profs = [
                        pr for pr in signed_in_profiles()
                        if pr != Path(self.user_data_dir).name
                    ]
                    for alt in avail_profs:
                        try:
                            logger.warning(f"Profile {self.user_data_dir} was busy; retrying with alternate signed-in profile {alt}...")
                            self.user_data_dir = str(config.BASE_DIR / alt)
                            context = p.chromium.launch_persistent_context(
                                user_data_dir=self.user_data_dir,
                                headless=self.headless,
                                viewport={"width": 1920, "height": 1080},
                                args=launch_args,
                            )
                            if context:
                                logger.info(f"Successfully launched fallback browser using profile {alt}!")
                                break
                        except Exception as alt_err:
                            logger.debug(f"Alternate profile {alt} also busy: {alt_err}")
                if not context:
                    raise launch_err

            page = context.new_page()
            sep = "&" if "?" in self.chart_url else "?"
            url = f"{self.chart_url}{sep}symbol={tv_symbol(symbol)}&interval=D"
            logger.info(f"Navigating to {url}")
            try:
                page.goto(url, wait_until="commit", timeout=30000)
            except Exception as e_goto:
                logger.warning(f"Chart navigation notice: {e_goto}")

            logger.info("Waiting for chart canvas to render...")
            try:
                try:
                    page.wait_for_selector("canvas", timeout=30000)
                except Exception:
                    logger.warning(f"[{symbol}] canvas not rendered in 30s; reloading the chart once.")
                    try:
                        page.reload(wait_until="commit", timeout=30000)
                    except Exception:
                        pass
                    page.wait_for_selector("canvas", timeout=30000)
            except Exception as e:
                error_screenshot = self.screenshots_dir / f"{symbol}_error.png"
                try:
                    page.screenshot(path=str(error_screenshot))
                except Exception:
                    pass
                logger.error(f"Failed to find canvas, screenshot saved to {error_screenshot}")
                # Close the browser before failing: a leaked context keeps the
                # profile's Singleton lock held and blocks every later job.
                try:
                    context.close()
                except Exception:
                    pass
                self._raise_no_canvas(symbol, e, error_screenshot)

            logger.info("Chart loaded. Settling 12s before opening Data Window & polling Pine outputs...")
            _t0_tv = time.time()
            time.sleep(12)

            # ── Ensure Data Window panel is open & visible ─────────────────────────
            logger.info("Ensuring Data Window is active and visible...")
            try:

                def _dw_visible(page):
                    # The real TradingView container is `.chart-data-window`
                    # (class `container-... chart-data-window`); there is no
                    # [data-name="data-window-container"] element.
                    return page.evaluate("""() => {
                        let el = document.querySelector('.chart-data-window');
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        if (r.width < 10 || r.height < 10) return false;
                        const cs = getComputedStyle(el);
                        return cs.display !== 'none' && cs.visibility !== 'hidden' &&
                               cs.opacity !== '0';
                    }""")

                def _object_tree_btn(page):
                    # Toggle button: <button data-name="object_tree"
                    #   aria-label="Object tree and data window"
                    #   aria-pressed="false|true">.
                    btn = page.query_selector('button[data-name="object_tree"]')
                    if btn:
                        return btn
                    # Fallback: find by label/title if attribute changed.
                    for h in page.query_selector_all('button, [role="button"]'):
                        attrs = " ".join(
                            filter(
                                None,
                                [
                                    h.get_attribute("data-name") or "",
                                    h.get_attribute("aria-label") or "",
                                    h.get_attribute("title") or "",
                                ],
                            )
                        ).lower()
                        if "object tree" in attrs or "data window" in attrs:
                            return h
                    return None

                def _pane_open(page):
                    # The pane is OPEN when the toggle button reports
                    # aria-pressed="true" AND the object-tree container is in
                    # the DOM. Both must hold to avoid a stale-closed state.
                    btn = _object_tree_btn(page)
                    if btn and btn.get_attribute("aria-pressed") == "true":
                        return True
                    return page.evaluate("""() => {
                        return !!document.querySelector('.widgetbar-widget-object_tree') ||
                               !!document.querySelector('.chart-data-window');
                    }""")

                def _ensure_pane_open(page):
                    # Open the pane ONLY if it is actually closed (aria-pressed
                    # != "true"). Clicking an already-open pane would toggle it
                    # shut. Use a REAL mouse click at the button's center
                    # coordinates so the topmost element (the button, not the
                    # inner <svg>/<path>) receives a trusted pointer event —
                    # TradingView toggles via pointer events, and Playwright's
                    # element.click() can land on the inner icon and be ignored.
                    btn = _object_tree_btn(page)
                    if not btn:
                        return False
                    if btn.get_attribute("aria-pressed") == "true":
                        return True
                    box = btn.bounding_box()
                    if box:
                        cx = box["x"] + box["width"] / 2
                        cy = box["y"] + box["height"] / 2
                        try:
                            page.mouse.click(cx, cy)
                        except Exception:
                            try:
                                btn.click(timeout=2000, force=True)
                            except Exception:
                                pass
                        time.sleep(1.0)
                        if btn.get_attribute("aria-pressed") == "true":
                            return True
                    # Last resort: forced element click.
                    try:
                        btn.click(timeout=2000, force=True)
                    except Exception:
                        pass
                    time.sleep(0.5)
                    return btn.get_attribute("aria-pressed") == "true"

                def _ensure_data_window_tab(page):
                    # The pane has two tabs: "Object tree" and "Data window".
                    # Make sure the Data window tab is the selected one.
                    try:
                        tab = page.query_selector("#data-window")
                        if tab and tab.get_attribute("aria-selected") != "true":
                            tbox = tab.bounding_box()
                            if tbox:
                                page.mouse.click(
                                    tbox["x"] + tbox["width"] / 2,
                                    tbox["y"] + tbox["height"] / 2,
                                )
                            else:
                                tab.click(timeout=1500, force=True)
                            time.sleep(0.8)
                            return True
                    except Exception:
                        pass
                    return False

                # Open the pane ONLY if it is actually closed — clicking an
                # already-open pane would toggle it shut. Then ensure the
                # "Data window" tab (not "Object tree") is the active one.
                opened = False
                for attempt in range(12):
                    if _dw_visible(page):
                        opened = True
                        break
                    if not _pane_open(page):
                        _ensure_pane_open(page)
                    else:
                        _ensure_data_window_tab(page)
                    _ensure_data_window_tab(page)
                    time.sleep(2.5)
                if not opened:
                    logger.warning(
                        "Data Window panel not open yet; re-triggering pane toggle and tab selection..."
                    )
                    _ensure_pane_open(page)
                    _ensure_data_window_tab(page)
                    time.sleep(4.0)
                    if _dw_visible(page):
                        opened = True
                if not opened:
                    logger.warning(
                        "Data Window UI panel still not visible after retries — proceeding with CSV export (CSV contains full indicator data)."
                    )
                else:
                    logger.info("Data Window is open and visible.")
                # Poll Data Window specifically for compiled Pine indicator plots (never bare OHLC legend) up to 60s total
                while time.time() - _t0_tv < 60:
                    try:
                        _pine_ready = page.evaluate("""() => {
                            const dw = document.querySelector('.chart-data-window');
                            if (!dw) return false;
                            const txt = (dw.innerText || '');
                            const hasPine = /MA 20|Setup Score|Buy Score|ATR14|Weinstein/i.test(txt);
                            const nums = txt.match(/[-+]?\\d+\\.\\d+/g) || [];
                            return hasPine && nums.length >= 30 && !/Loading\\.\\.\\./i.test(txt);
                        }""")
                        if _pine_ready:
                            break
                    except Exception:
                        pass
                    time.sleep(2)
                time.sleep(2)  # final render settle
                logger.info(f"Pine Data Window ready in {time.time() - _t0_tv:.1f}s.")
            except Exception as e:
                logger.warning(f"Error while ensuring Data Window is active: {e}")

            logger.info("Capture initiated!")
            safe_symbol = symbol.replace(":", "_")
            ticker_dir = self.screenshots_dir / safe_symbol
            ticker_dir.mkdir(parents=True, exist_ok=True)

            # ── 1. Wide-view chart screenshot (default range) ─────────────────────
            # Taken BEFORE the Go-to, so it keeps the long structural view: where price
            # sits against the 200MA, prior swings, the overall stage. The gem needs that
            # context and it is not visible once we zoom in. Pan right + zoom out first so
            # the view scrolls into future space and widens the context window.
            self._pan_zoom_chart(page)
            chart_path = ticker_dir / f"{safe_symbol}_chart.png"
            logger.info("Taking wide-view chart screenshot...")
            page.screenshot(path=str(chart_path))

            use_vision_scrape = os.getenv("DEEP_RESEARCH_VISION", "0").strip().lower() in ("1", "true", "yes")
            zoom_start_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
            if use_vision_scrape:
                # ── 2. Zoomed screenshot (only when DEEP_RESEARCH_VISION=1) ───────────────
                logger.info(f"Setting range to 3 months for zoomed screenshot (range: {zoom_start_date} -> today)...")
                try:
                    try:
                        page.keyboard.press("Escape")
                        time.sleep(0.5)
                        page.keyboard.press("Alt+r")
                        time.sleep(1.0)
                    except Exception:
                        pass
                    try:
                        page.wait_for_selector(GOTO_BTN, state="visible", timeout=5000)
                        page.locator(GOTO_BTN).click(force=True, timeout=5000)
                    except Exception:
                        page.keyboard.press("Alt+g")
                    try:
                        page.click('button:has-text("Custom range")', timeout=2000)
                    except Exception:
                        pass
                    time.sleep(0.5)
                    if page.is_visible(GOTO_START):
                        page.fill(GOTO_START, zoom_start_date, timeout=5000)
                        page.fill(GOTO_END, datetime.now().strftime("%Y-%m-%d"), timeout=5000)
                        page.click(GOTO_SUBMIT, timeout=5000)
                        time.sleep(settle_s)
                except Exception as e:
                    logger.warning(f"Go-to-date selector bypassed: {e}")

                self._pan_zoom_chart(page, move_right=4, zoom_out=0)
                page.keyboard.press("Escape")
                time.sleep(0.5)
                zoom_path = ticker_dir / f"{safe_symbol}_chart_zoom.png"
                page.screenshot(path=str(zoom_path))
                logger.info(f"Saved zoomed chart screenshot to {zoom_path}")

            # ── 2c. Download chart CSV (the Data Window source) ───────────────
            # This ALWAYS runs: vision only controls the PNG screenshots, never the CSV export.
            if lookback_days != 90:
                try:
                    start_date = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
                    logger.info(f"Setting range for CSV download (range: {start_date} -> today)...")
                    try:
                        page.locator(GOTO_BTN).click(force=True, timeout=5000)
                    except Exception:
                        page.keyboard.press("Alt+g")
                    
                    try:
                        page.click('button:has-text("Custom range")', timeout=2000)
                    except Exception:
                        pass
                    time.sleep(0.5)
                    
                    if page.is_visible(GOTO_START):
                        page.fill(GOTO_START, start_date, timeout=5000)
                        page.fill(GOTO_END, datetime.now().strftime("%Y-%m-%d"), timeout=5000)
                        page.click(GOTO_SUBMIT, timeout=5000)
                        time.sleep(settle_s)
                except Exception as e:
                    logger.warning(f"Go-to-date selector bypassed for CSV: {e}")
                
            csv_path = ticker_dir / f"{safe_symbol}_datawindow.csv"
            data_window_path = ticker_dir / f"{safe_symbol}_datawindow.json"

            page.click(MENU_BTN, timeout=15000)
            page.click(DL_ITEM, timeout=15000)
            with page.expect_download(timeout=90000) as info:
                page.click(DL_BTN, timeout=15000)
            dl = info.value

            # The saved filename carries whatever symbol was ACTUALLY charted. If the
            # URL symbol never applied, the layout is still on its own default and we
            # would file another company's data under this ticker - a silent
            # wrong-data bug, so refuse it rather than write it.
            name = dl.suggested_filename or f"{safe_symbol}, 1D.csv"
            charted = name.split(",")[0].split("_")[-1].strip()
            wanted = symbol.split(":")[-1].strip()
            if charted.upper() != wanted.upper():
                raise ValueError(f"charted {charted}, not {wanted} - symbol never applied")

            dl.save_as(str(csv_path))
            logger.info(f"Saved chart CSV to {csv_path}")

            from src.data.csv_adapter import csv_to_datawindow, MIN_COLS
            import pandas as pd

            # Validate column count; if indicators didn't finish compiling, wait up to 3 times for Pine Script
            for compile_attempt in range(1, 4):
                try:
                    check_df = pd.read_csv(str(csv_path), nrows=2)
                    if len(check_df.columns) >= MIN_COLS:
                        break
                    logger.warning(
                        f"CSV only has {len(check_df.columns)} columns (expected >={MIN_COLS}) on attempt {compile_attempt}/3. "
                        f"Indicators still compiling in TradingView. Waiting 20s for Pine Script to finish and re-downloading..."
                    )
                    time.sleep(20)
                    page.click(MENU_BTN, timeout=15000)
                    page.click(DL_ITEM, timeout=15000)
                    with page.expect_download(timeout=90000) as retry_info:
                        page.click(DL_BTN, timeout=15000)
                    retry_dl = retry_info.value
                    retry_dl.save_as(str(csv_path))
                    logger.info(f"Re-saved chart CSV to {csv_path} (attempt {compile_attempt})")
                except Exception as check_err:
                    logger.debug(f"Pre-check on CSV columns encountered: {check_err}")

            data_dict, hist_df, realvol_10d, ret_10d = csv_to_datawindow(
                str(csv_path), str(data_window_path), ticker=safe_symbol
            )
            logger.info(
                f"Snapshot -> {data_window_path} "
                f"(bar_date={data_dict.get('bar_date')}, rows={len(hist_df)}, "
                f"realvol_10d={realvol_10d}, ret_10d={ret_10d})"
            )

            # ── 3. Plain Chart Screenshot (only when DEEP_RESEARCH_VISION=1) ─────────────
            if use_vision_scrape:
                sep_plain = "&" if "?" in self.plain_chart_url else "?"
                plain_url = f"{self.plain_chart_url}{sep_plain}symbol={tv_symbol(symbol)}&interval=D"
                logger.info(f"Navigating to Plain Chart layout: {plain_url}")
                try:
                    try:
                        page.goto(plain_url, wait_until="commit", timeout=30000)
                    except Exception as e_plain_goto:
                        logger.warning(f"Plain chart navigation notice: {e_plain_goto}")
                    page.wait_for_selector("canvas", timeout=20000)
                    time.sleep(3.0)
                    try:
                        page.keyboard.press("Alt+r")
                        time.sleep(0.5)
                        page.wait_for_selector(GOTO_BTN, state="visible", timeout=3000)
                        page.click(GOTO_BTN, timeout=3000)
                        try:
                            page.click('button:has-text("Custom range")', timeout=1500)
                        except Exception:
                            pass
                        if page.is_visible(GOTO_START):
                            page.fill(GOTO_START, zoom_start_date, timeout=3000)
                            page.fill(GOTO_END, datetime.now().strftime("%Y-%m-%d"), timeout=3000)
                            page.click(GOTO_SUBMIT, timeout=3000)
                            time.sleep(2.0)
                    except Exception as e_goto:
                        logger.debug(f"Plain chart range jump bypassed: {e_goto}")
                    self._pan_zoom_chart(page, move_right=4, zoom_out=0)
                    page.keyboard.press("Escape")
                    time.sleep(0.5)
                    plain_path = ticker_dir / f"{safe_symbol}_chart_plain.png"
                    page.screenshot(path=str(plain_path))
                    logger.info(f"Saved plain chart screenshot to {plain_path}")
                except Exception as e_plain:
                    logger.warning(f"[{symbol}] Plain chart capture failed: {e_plain}")

            context.close()
            logger.info(f"Finished capturing {symbol}.")


if __name__ == "__main__":
    import concurrent.futures
    import sys

    # Fixed, pre-logged-in Chrome profiles (one per parallel worker so sessions
    # never collide on the Singleton lock). Only the existing profiles are used,
    # signed-in ones first — the saved layout is private and a signed-out
    # profile gets TradingView's "Can't open this chart layout" page.
    CHROME_PROFILES = rank_profiles_signed_in_first(
        [p.name for p in config.BASE_DIR.glob("tv_chrome_profile_*") if p.is_dir()]
    ) or ["tv_chrome_profile_1"]
    logger.info(f"Chrome profiles (signed-in first): {CHROME_PROFILES}")

    symbols = []
    target_date = None
    for arg in sys.argv[1:]:
        if arg.startswith("--date="):
            target_date = arg.split("=", 1)[1]
        else:
            symbols.append(arg)
    if not symbols:
        symbols = ["NASDAQ:NVDA"]

    def _run_one(idx_symbol):
        idx, symbol = idx_symbol
        profile = CHROME_PROFILES[idx % len(CHROME_PROFILES)]
        scraper = TVScraper(chrome_profile=profile, target_date=target_date)
        try:
            scraper.capture_ticker(symbol)
        except Exception as e:
            logger.error(f"Scrape failed for {symbol} (profile {profile}): {e}")

    logger.info(f"Scraping {len(symbols)} ticker(s) across {len(CHROME_PROFILES)} Chrome profiles...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(CHROME_PROFILES)) as executor:
        list(executor.map(_run_one, list(enumerate(symbols))))