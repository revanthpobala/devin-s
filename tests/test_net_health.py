import json
import time
import socket
from unittest.mock import patch

from src.clients import net_health
from src.clients.quote_router import CircuitBreaker


def test_dns_cache_serves_stale_answer_when_resolver_fails():
    net_health._dns_cache.clear()
    good = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 443))]
    with patch.object(net_health, "_real_getaddrinfo", return_value=good):
        assert net_health._cached_getaddrinfo("example.test", 443) == good
    with patch.object(net_health, "_real_getaddrinfo", side_effect=socket.gaierror("down")), patch.object(net_health, "DNS_TTL_S", 0.0):
        assert net_health._cached_getaddrinfo("example.test", 443) == good


def test_dns_failure_without_cache_still_raises():
    net_health._dns_cache.clear()
    with patch.object(net_health, "_real_getaddrinfo", side_effect=socket.gaierror("down")):
        try:
            net_health._cached_getaddrinfo("never-seen.test", 443)
        except OSError:
            return
    raise AssertionError("expected OSError")


def test_open_breaker_admits_a_single_probe_after_cooldown():
    b = CircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
    b.record_failure("x")
    b.record_failure("x")
    assert b.is_available() is False
    b._cooldown_until = 0.0
    assert [b.is_available() for _ in range(4)] == [True, False, False, False]
    b.record_success()
    assert b.is_available() is True


def test_probe_row_shape():
    with patch.object(net_health, "_real_getaddrinfo", side_effect=socket.gaierror("down")), \
         patch.object(net_health, "_timed_connect", return_value={"ok": True, "ms": 5}):
        row = net_health.probe_once()
    assert set(row["raw"]) == {"1.1.1.1", "8.8.8.8"}
    assert all(v["dns"]["ok"] is False and v["tcp"] is None for v in row["hosts"].values())


def _probe(ts, ok):
    return json.dumps({"ts": ts, "hosts": {"h": {"tcp": {"ok": ok}}}, "raw": {"1.1.1.1": {"ok": ok}}})


def test_link_up_reads_recent_probes(tmp_path, monkeypatch):
    import time

    p = tmp_path / "probe.jsonl"
    monkeypatch.setattr(net_health, "probe_path", lambda: p)
    assert net_health.link_up() is True
    now = time.time()
    p.write_text("\n".join(_probe(now - s, False) for s in (60, 30, 5)) + "\n")
    assert net_health.link_up() is False
    p.write_text("\n".join([_probe(now - 60, False), _probe(now - 5, True)]) + "\n")
    assert net_health.link_up() is True
    p.write_text(_probe(now - 600, False) + "\n")
    assert net_health.link_up() is True


def test_vix_falls_back_to_last_good_when_link_down(tmp_path, monkeypatch):
    from src.clients import macro_client as mc

    monkeypatch.setattr(mc, "_vix_path", lambda: tmp_path / "vix.json")
    monkeypatch.setattr(mc, "_fmp", lambda: None)
    mc._save_last_vix(24.5, 3.2)
    monkeypatch.setattr(net_health, "link_up", lambda *a, **k: False)
    out = mc.get_vix()
    assert out.startswith("VIX: 24.50") and "stale" in out
    (tmp_path / "vix.json").write_text(json.dumps({"price": 24.5, "chg": 3.2, "ts": time.time() - 7 * 3600}))
    assert mc.get_vix() == "VIX: N/A"


def test_research_feed_serves_stale_when_link_down(tmp_path, monkeypatch):
    from src.logic.deep_research import feed

    monkeypatch.setattr(feed.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(net_health, "link_up", lambda *a, **k: True)
    monkeypatch.setattr(feed, "_fetch", lambda t: "AAA 10.00")
    assert feed.quote_text("AAA") == "AAA 10.00"
    feed._path("AAA").write_text(json.dumps({"ts": time.time() - 3600, "text": "AAA 10.00"}))
    monkeypatch.setattr(net_health, "link_up", lambda *a, **k: False)
    out = feed.quote_text("AAA")
    assert out.startswith("[STALE") and "AAA 10.00" in out
    assert feed.quote_text("ZZZ") == ""
    assert feed.warm(["AAA", "ZZZ"]) == {"AAA": "stale", "ZZZ": "missing"}
