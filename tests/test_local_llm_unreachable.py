import contextlib
from types import SimpleNamespace

import pytest

from src.clients import llm_client as lc


def _fake_client(create):
    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        models=SimpleNamespace(list=lambda: SimpleNamespace(data=[SimpleNamespace(id="gpt-4")])),
    )


@pytest.fixture
def local_transport(monkeypatch):
    monkeypatch.setattr(lc, "_wait_for_spare_slot", lambda *a, **k: None)
    monkeypatch.setattr(lc, "_kv_reservation", lambda tokens: contextlib.nullcontext())


def test_assert_local_llm_ready_raises_when_nothing_listens(monkeypatch):
    monkeypatch.setattr(lc, "local_llm_ready", lambda timeout=2.0: False)
    monkeypatch.setattr(lc, "_local_llm_process", lambda: None)
    with pytest.raises(lc.LocalLLMUnreachableError):
        lc.assert_local_llm_ready()


def test_assert_local_llm_ready_passes_when_up(monkeypatch):
    monkeypatch.setattr(lc, "local_llm_ready", lambda timeout=2.0: True)
    lc.assert_local_llm_ready()


def test_local_llm_status_distinguishes_starting_from_offline(monkeypatch):
    monkeypatch.setattr(lc, "local_llm_ready", lambda timeout=2.0: False)
    monkeypatch.setattr(lc, "_local_llm_process", lambda: 4242)
    assert lc.local_llm_status() == "starting"

    monkeypatch.setattr(lc, "_local_llm_process", lambda: None)
    assert lc.local_llm_status() == "offline"

    monkeypatch.setattr(lc, "local_llm_ready", lambda timeout=2.0: True)
    assert lc.local_llm_status() == "online"


def test_assert_local_llm_ready_waits_for_a_starting_server(monkeypatch):
    probes = iter([False, False, True])
    monkeypatch.setattr(lc, "local_llm_ready", lambda timeout=2.0: next(probes))
    monkeypatch.setattr(lc, "_local_llm_process", lambda: 4242)
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)

    lc.assert_local_llm_ready(wait_s=60)


def test_assert_local_llm_ready_raises_when_loading_process_dies(monkeypatch):
    pids = iter([4242, None])
    monkeypatch.setattr(lc, "local_llm_ready", lambda timeout=2.0: False)
    monkeypatch.setattr(lc, "_local_llm_process", lambda: next(pids))
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)

    with pytest.raises(lc.LocalLLMUnreachableError):
        lc.assert_local_llm_ready(wait_s=60)


def test_query_local_llm_raises_when_local_server_down(local_transport, monkeypatch):
    class APIConnectionError(Exception):
        pass

    def create(**kw):
        raise APIConnectionError("Connection error.")

    monkeypatch.setattr(lc, "_build_client_and_model", lambda *a, **k: (_fake_client(create), "gpt-4", "local"))

    with pytest.raises(lc.LocalLLMUnreachableError):
        lc.query_local_llm(system_prompt="sys", user_prompt="hi", use_tools=False)


def test_query_local_llm_still_returns_empty_on_generation_failure(local_transport, monkeypatch):
    def create(**kw):
        raise ValueError("bad grammar")

    monkeypatch.setattr(lc, "_build_client_and_model", lambda *a, **k: (_fake_client(create), "gpt-4", "local"))

    assert lc.query_local_llm(system_prompt="sys", user_prompt="hi", use_tools=False) == ""


def test_messages_have_images_detects_vision_parts():
    assert lc._messages_have_images([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [{"type": "text", "text": "x"}, {"type": "image_url", "image_url": {"url": "data:"}}]},
    ])
    assert not lc._messages_have_images([{"role": "user", "content": [{"type": "text", "text": "x"}]}])


def test_vision_requests_are_serialized_across_processes(tmp_path, monkeypatch):
    import subprocess
    import sys
    import textwrap
    import threading

    lock_path = str(tmp_path / "vision.lock")
    trace_path = tmp_path / "trace.log"
    monkeypatch.setattr(lc, "_VISION_LOCK_PATH", lock_path)
    repo_root = str(__import__("pathlib").Path(__file__).resolve().parents[1])
    holder = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from src.clients import llm_client as lc
        lc._VISION_LOCK_PATH = sys.argv[1]
        trace = Path(sys.argv[2])
        with lc._local_vision_lock():
            trace.write_text("CHILD_HELD\\n", encoding="utf-8")
            print("HELD", flush=True)
            sys.stdin.readline()
            with trace.open("a", encoding="utf-8") as f:
                f.write("CHILD_RELEASING\\n")
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder, lock_path, str(trace_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=repo_root,
    )
    acquired_event = threading.Event()

    def _acquire_in_parent():
        with lc._local_vision_lock():
            with trace_path.open("a", encoding="utf-8") as f:
                f.write("PARENT_ACQUIRED\n")
            acquired_event.set()

    t = threading.Thread(target=_acquire_in_parent)
    try:
        assert proc.stdout.readline().strip() == "HELD"
        t.start()
        assert not acquired_event.wait(timeout=0.15), "parent entered vision lock while child still held it"
        proc.stdin.write("GO\n")
        proc.stdin.flush()
        proc.stdin.close()
        t.join(timeout=10)
    finally:
        proc.wait(timeout=30)
        proc.stdout.close()

    assert acquired_event.is_set()
    assert trace_path.read_text(encoding="utf-8").splitlines() == [
        "CHILD_HELD",
        "CHILD_RELEASING",
        "PARENT_ACQUIRED",
    ]


def test_heavy_tool_summarizer_uses_external_openrouter_with_focus(monkeypatch):
    from types import SimpleNamespace

    captured = {}

    class _FakeComp:
        def create(self, **kw):
            captured.update(kw)
            msg = SimpleNamespace(content="- Q4 revenue guidance: $385M-$420M\n- Filing date: 2026-11-05\n- Cash: $210M; Debt: $85M", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeComp()), max_retries=2)
    monkeypatch.setenv("_TEST_ALLOW_EXT_SUMMARIZER", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-ext")
    monkeypatch.setattr(lc, "_build_client_and_model", lambda use_or, model=None: (fake_client, "z-ai/glm-5.3-flash", "openrouter"))

    raw = "SEC 8-K FILING " + ("Revenue $385M-$420M, Cash $210M. " * 80)
    out = lc.summarize_heavy_tool_external("fetch_sec_filings", raw, focus="extract Q4 guidance and debt verbatim")
    assert "External Verbatim Extract via z-ai/glm-5.3-flash" in out
    assert "$385M-$420M" in out
    assert "extract Q4 guidance and debt verbatim" in captured["messages"][1]["content"]
    assert captured["extra_body"] == {"reasoning": {"effort": "low"}}


def test_research_wrap_up_flag_lifecycle(tmp_path, monkeypatch):
    from src.utils import research_wrap_up as rw

    monkeypatch.setattr(rw, "_LOGS_DIR", tmp_path)
    monkeypatch.setenv("RESEARCH_JOB_ID", "job_test_NVDA")
    monkeypatch.setenv("RESEARCH_TICKER", "NVDA")
    assert rw.is_wrap_up_requested() is False

    rw.request_wrap_up("job_test_NVDA", "NVDA")
    assert rw.is_wrap_up_requested() is True
    assert rw.is_wrap_up_requested(ticker="NVDA") is True

    rw.clear_wrap_up("job_test_NVDA", "NVDA")
    assert rw.is_wrap_up_requested() is False


def test_schwab_options_flow_targeted_query_filters_and_expiry_walls(monkeypatch):
    from src.clients import schwab_client as sc

    sc._OPTIONS_FLOW_CACHE.clear()
    monkeypatch.setattr(sc, "get_schwab_client", lambda: object())
    fake_chain = {
        "status": "SUCCESS",
        "underlyingPrice": 100.0,
        "callExpDateMap": {
            "2026-12-18:24": {
                "100.0": [{"totalVolume": 300, "openInterest": 500, "bid": 4.0, "ask": 4.2, "last": 4.2, "daysToExpiration": 24, "delta": 0.52, "volatility": 42.0, "inTheMoney": False}],
                "110.0": [{"totalVolume": 1800, "openInterest": 200, "bid": 1.4, "ask": 1.5, "last": 1.5, "daysToExpiration": 24, "delta": 0.25, "volatility": 45.0, "inTheMoney": False}],
            },
            "2027-06-18:206": {
                "120.0": [{"totalVolume": 900, "openInterest": 150, "bid": 8.0, "ask": 8.2, "last": 8.2, "daysToExpiration": 206, "delta": 0.40, "volatility": 39.0, "inTheMoney": False}],
            },
        },
        "putExpDateMap": {
            "2026-12-18:24": {
                "92.0": [{"totalVolume": 600, "openInterest": 900, "bid": 1.9, "ask": 2.0, "last": 1.9, "daysToExpiration": 24, "delta": -0.25, "volatility": 50.0, "inTheMoney": False}],
            },
        },
    }
    captured_days = []

    def _fake_raw(sym, strike_count=80, days_out=90, force_refresh=False):
        captured_days.append(days_out)
        return fake_chain

    monkeypatch.setattr(sc, "fetch_schwab_option_chain_raw", _fake_raw)

    # 1. Near-term OTM CALL ASK_BUY sorted by vol_to_oi -> surfaces 24d $110C (9.0x Vol/OI) + 25d skew (+5.0%) & OI walls
    out = sc.get_unusual_options_flow(
        "NVDA",
        contract_type="CALL",
        min_dte=14,
        max_dte=45,
        moneyness="OTM",
        aggressor_side="ASK_BUY",
        sort_by="vol_to_oi",
        query_intent="Check fresh OTM call sweeps 14-45 DTE",
    )
    assert "Check fresh OTM call sweeps 14-45 DTE" in out
    assert "$110.0" in out and "9.0x" in out
    assert "2027-06-18" not in out  # filtered out by max_dte=45
    assert "+5.0%" in out  # 25d put IV 50% - call IV 45% = +5.0% skew
    assert "$100.0 (500)" in out and "$92.0 (900)" in out  # Call & Put OI walls

    # 2. Long-dated LEAPS query (max_dte=250) automatically expands Schwab chain days_out > 90
    out_leaps = sc.get_unusual_options_flow("NVDA", min_dte=150, max_dte=250, contract_type="CALL")
    assert 250 in captured_days
    assert "2027-06-18 (206d)" in out_leaps and "$120.0" in out_leaps


def test_wrap_up_bursts_pass2_to_external_cloud_while_normal_stays_local(tmp_path, monkeypatch):
    from src.logic.deep_research import pass2
    from src.utils import research_wrap_up as rw

    monkeypatch.setattr(rw, "_LOGS_DIR", tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-burst")
    monkeypatch.setenv("WRAP_UP_MODEL", "z-ai/glm-5.3-flash")

    calls = []

    def _fake_q(**kw):
        calls.append((kw.get("use_openrouter"), kw.get("model"), kw.get("use_tools")))
        return "# NVDA | Report\n" + ("Detailed quantitative thesis. " * 20)

    monkeypatch.setattr(pass2, "query_local_llm", _fake_q)

    # 1. Normal run (wrap-up NOT clicked) -> stays 100% on Local GPU (use_openrouter=False, tools enabled)
    pass2._call_model("sys", "usr", [], "2026-11-24", False, "Model A", "NVDA", max_tool_batches=2)
    assert calls[-1] == (False, None, True)

    # 2. User clicked '⚡ Finish' -> bursts Model A/B synthesis to external OpenRouter model with 0 tool loops
    rw.request_wrap_up("job_burst", "NVDA")
    pass2._call_model("sys", "usr", [], "2026-11-24", False, "Model A", "NVDA", max_tool_batches=2)
    assert calls[-1] == (True, "z-ai/glm-5.3-flash", False)




