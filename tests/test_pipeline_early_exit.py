"""No plan + not held: the pipeline writes the NO TRADE stub without Models A/B, debate or live fetch."""
import json

from src import config
from src.logic.deep_research import pipeline

DW_NO_PLAN = {"close": 100.0, "MA 50 Mid": 92.0, "bar_date": "2026-11-02", "time": "2026-11-02"}


def test_no_plan_not_held_skips_models(monkeypatch, tmp_path):
    date_str = "2026-11-02"
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)

    gems = tmp_path / "gems"
    gems.mkdir()
    for name in ("revanth-original-gem.md", "response.md", "revanth-bible.md"):
        (gems / name).write_text("gem", encoding="utf-8")

    safe = "XXX"
    tdir = tmp_path / "data" / "raw" / date_str / safe
    tdir.mkdir(parents=True)
    (tdir / f"{safe}_chart.png").write_bytes(b"png")
    (tdir / f"{safe}_datawindow.json").write_text(json.dumps(DW_NO_PLAN), encoding="utf-8")
    (tdir / f"{safe}_triage.json").write_text(json.dumps({"triage": "WATCH", "setup_lane": "WATCH_SHADOW"}), encoding="utf-8")

    calls = {"contract": []}
    monkeypatch.setattr("src.logic.deep_research.deterministic.run_contract",
                        lambda *a, **kw: calls["contract"].append({"args": a, "kw": kw}) or {"ticker": safe})
    monkeypatch.setattr("src.logic.deep_research.pass2.run_pass2",
                        lambda *a, **kw: calls.setdefault("pass2", []).append(kw))
    monkeypatch.setattr("src.logic.deep_research.debate.run_debate",
                        lambda *a, **kw: calls.setdefault("debate", []).append(kw))
    monkeypatch.setattr("src.logic.deep_research.live_fetcher.fetch_live_context",
                        lambda *a, **kw: calls.setdefault("live", []).append(kw))
    monkeypatch.setattr("src.logic.deep_research.live_fetcher.pull_macro_news", lambda *a, **kw: "")
    monkeypatch.setattr("src.tracking.position_state.list_open", lambda: {})
    monkeypatch.setattr("src.clients.schwab_client.get_all_active_positions", lambda: [])
    monkeypatch.setattr("src.tracking.watch_manager.record_research_timing", lambda *a, **kw: None)

    pipeline.run_deep_research(date_str, target_ticker=safe, force=False)

    assert calls["contract"], "run_contract was never called for the stub"
    assert calls["contract"][0]["kw"]["side"] is None
    assert "pass2" not in calls and "debate" not in calls and "live" not in calls


def test_no_plan_but_held_does_not_early_exit(monkeypatch, tmp_path):
    """A held name with no plan skips the stub path: doc_side is LONG (manage mode) and the
    pipeline proceeds into the live-context fetch stage."""
    import pytest

    date_str = "2026-11-02"
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)

    gems = tmp_path / "gems"
    gems.mkdir()
    for name in ("revanth-original-gem.md", "response.md", "revanth-bible.md"):
        (gems / name).write_text("gem", encoding="utf-8")

    safe = "AMZN"
    tdir = tmp_path / "data" / "raw" / date_str / safe
    tdir.mkdir(parents=True)
    (tdir / f"{safe}_chart.png").write_bytes(b"png")
    (tdir / f"{safe}_datawindow.json").write_text(json.dumps(DW_NO_PLAN), encoding="utf-8")

    monkeypatch.setattr("src.clients.schwab_client.get_all_active_positions",
                        lambda: [{"ticker": "AMZN", "quantity": 133}])
    monkeypatch.setattr("src.tracking.position_state.list_open", lambda: {})
    monkeypatch.setattr("src.logic.deep_research.live_fetcher.pull_macro_news", lambda *a, **kw: "")
    monkeypatch.setattr("src.tracking.watch_manager.record_research_timing", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.deep_research.deterministic.run_contract",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("held name took the stub path")))

    # The first call past the early-exit point: if it fires, manage mode was entered.
    def _live(*a, **kw):
        raise RuntimeError("LIVE_CONTEXT_REACHED")

    monkeypatch.setattr("src.logic.deep_research.live_fetcher.fetch_live_context", _live)

    with pytest.raises(RuntimeError, match="LIVE_CONTEXT_REACHED"):
        pipeline.run_deep_research(date_str, target_ticker=safe, force=True)


def test_default_mid_tier_runs_bull_bear_debate_and_wires_outputs(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    from src.logic.deep_research.debate import DebateResult
    from src.logic.deep_research.pass2 import Pass2Result

    date_str = "2026-11-02"
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.delenv("SKIP_DEBATE", raising=False)

    gems = tmp_path / "gems"
    gems.mkdir()
    for name in ("revanth-original-gem.md", "response.md", "revanth-bible.md"):
        (gems / name).write_text("gem", encoding="utf-8")

    safe = "NVDA"
    tdir = tmp_path / "data" / "raw" / date_str / safe
    tdir.mkdir(parents=True)
    (tdir / f"{safe}_chart.png").write_bytes(b"png")
    dw_plan = {
        "close": 100.0,
        "Close": 100.0,
        "Long Entry": 99.0,
        "Long Entry Zone Bot": 98.0,
        "Long Entry Zone Top": 100.0,
        "Long Stop Loss": 95.0,
        "Long Target": 112.0,
        "Long RR At Market": 2.4,
        "RSI2 ATR14": 2.5,
        "bar_date": date_str,
        "time": date_str,
    }
    (tdir / f"{safe}_datawindow.json").write_text(json.dumps(dw_plan), encoding="utf-8")

    calls = {}
    fake_ctx = SimpleNamespace(
        live_quote_block="Last: 100.00",
        fresh_news="fresh",
        av_block="av",
        institutional_block="inst",
        grounded_block="grounded",
        macro_grounded_block="macro_g",
        gex_block="gex",
        earnings_fact_block="earn",
        darkpool_block="dp",
        sec_sections=[],
        grounded_sections=[],
        market_events_sections=[],
        market_tape_block="",
        market_tape={},
    )

    def _fake_debate(ticker, d_str, payload, out_tdir, dw_str="", force_local=False, force_remote=False):
        calls["debate"] = {"ticker": ticker, "force_local": force_local, "force_remote": force_remote, "payload": payload}
        return DebateResult(
            bull_case="Bull cites Long RR At Market 2.4",
            bear_case="Bear cites overhead supply",
            bull_rebuttal="Bull rebuttal text",
            bear_rebuttal="Bear rebuttal text",
        )

    def _fake_pass2(**kw):
        calls["pass2"] = kw
        return Pass2Result(
            response="# NVDA | Model A\n\n" + ("The bull case cites Long RR At Market 2.4 and the Pine zone. " * 20),
            ind_response="# NVDA | Model B\n\n" + ("The independent study cites volume profile and macro context. " * 20),
        )

    def _fake_contract(*a, **kw):
        calls["contract"] = kw
        return {"ticker": safe}

    from unittest.mock import MagicMock

    if "schwab" not in sys.modules:
        monkeypatch.setitem(sys.modules, "schwab", MagicMock())
    monkeypatch.setitem(sys.modules, "src.plugins", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "src.plugins.schwab_plugin",
        SimpleNamespace(format_active_position_block=lambda *a, **kw: ""),
    )
    monkeypatch.setattr("src.logic.deep_research.debate.run_debate", _fake_debate)
    monkeypatch.setattr("src.logic.deep_research.pass2.run_pass2", _fake_pass2)
    monkeypatch.setattr("src.logic.deep_research.deterministic.run_contract", _fake_contract)
    monkeypatch.setattr("src.logic.deep_research.live_fetcher.fetch_live_context", lambda *a, **kw: fake_ctx)
    monkeypatch.setattr("src.logic.deep_research.live_fetcher.save_deep_context", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.deep_research.live_fetcher.pull_macro_news", lambda *a, **kw: "")
    monkeypatch.setattr("src.logic.deep_research.tv_strategies.load_tv_strategies", lambda *a, **kw: "")
    monkeypatch.setattr("src.logic.deep_research.prefetch.prefetch_deep_research_context", lambda *a, **kw: {})
    monkeypatch.setattr("src.logic.prefetch_facts.build_prefetch_block", lambda *a, **kw: "")
    monkeypatch.setattr("src.tracking.position_state.list_open", lambda: {})
    monkeypatch.setattr("src.clients.schwab_client.get_all_active_positions", lambda: [])
    monkeypatch.setattr("src.clients.schwab_client.get_active_position_for_ticker", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.watch_manager.record_research_timing", lambda *a, **kw: None)

    pipeline.run_deep_research(date_str, target_ticker=safe, force=True, tier="MID")

    assert "debate" in calls, "MID tier deep research must execute Bull/Bear debate"
    assert "Bull cites Long RR At Market 2.4" in calls["pass2"]["user_prompt"]
    assert "BULL / BEAR DEBATE" in calls["contract"]["inputs_md"]
    assert "Bear cites overhead supply" in calls["contract"]["debate_md"]
    debate_report = tmp_path / "reports" / date_str / f"{safe}_debate.md"
    assert debate_report.exists()
    assert "Bull Rebuttal" in debate_report.read_text(encoding="utf-8")


def test_debate_remote_fallback_and_non_empty_cache(monkeypatch, tmp_path):
    from src.logic.deep_research import debate

    calls = []

    def _fake_llm(**kw):
        calls.append(kw["use_openrouter"])
        return "Remote argument" if kw["use_openrouter"] else ""

    monkeypatch.setattr(debate, "_local_server_up", lambda: True)
    monkeypatch.setattr(debate, "query_local_llm", _fake_llm)

    res = debate.run_debate("AAPL", "2026-11-02", "DATA PAYLOAD:\n{}", tmp_path, dw_str='{"close":100}')
    assert res.bull_case == "Remote argument"
    assert res.bear_case == "Remote argument"
    assert (tmp_path / "AAPL_debate_v2.json").exists()
    assert True in calls


def test_empty_debate_skips_rebuttals_and_returns_empty_block(monkeypatch, tmp_path):
    from src.logic.deep_research import debate

    call_count = {"n": 0}

    def _empty_llm(**kw):
        call_count["n"] += 1
        return ""

    monkeypatch.setattr(debate, "_local_server_up", lambda: False)
    monkeypatch.setattr(debate, "query_local_llm", _empty_llm)

    res = debate.run_debate(
        "MSFT", "2026-11-02", "DATA PAYLOAD:\n{}", tmp_path / "nested", dw_str='{"close":200}', force_local=True
    )
    assert call_count["n"] == 2, "empty Round 1 must not fire Round 2 rebuttal LLM calls"
    assert not (tmp_path / "nested" / "MSFT_debate_v2.json").exists()
    assert debate.format_debate_block(res) == ""
    assert debate.format_debate_markdown("MSFT", "2026-11-02", res) == ""


def test_record_research_completed_has_no_name_error(monkeypatch):
    from src.logic.deep_research.arbitration import _record_research_completed

    recorded = {}
    monkeypatch.setattr(
        "src.tracking.watch_manager.record_last_researched",
        lambda **kw: recorded.update(kw),
    )
    _record_research_completed(
        "TSLA",
        "2026-11-02",
        {"Action Long Code": 20, "Short Stop Loss": 260.0, "Short Target": 220.0, "Short RR At Market": 2.5},
        {"side": "SHORT"},
    )
    assert recorded["ticker"] == "TSLA"
    assert recorded["stop"] == 260.0
    assert recorded["target"] == 220.0


