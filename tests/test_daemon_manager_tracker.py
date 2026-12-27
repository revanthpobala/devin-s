import os
from unittest.mock import MagicMock

import src.ui.services.daemon_manager as dm


class _FakeProc:
    def __init__(self, pid: int, name: str, cmdline: list[str]):
        self.pid = pid
        self.info = {"pid": pid, "name": name}
        self._cmdline = cmdline
        self.terminated = False
        self.killed = False

    def cmdline(self):
        return self._cmdline

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def test_stop_tracker_processes_kills_all_main_loop_only(monkeypatch):
    import psutil
    from src.ui import state

    monkeypatch.setattr(state, "TRACKER_PROCESS", None)
    my_pid = os.getpid()
    p_me = _FakeProc(my_pid, "python.exe", ["python.exe", "main.py", "--loop"])
    p_wrap = _FakeProc(1001, "python.exe", ["D:\\Stock\\.venv\\Scripts\\python.exe", "main.py", "--loop"])
    p_child = _FakeProc(1002, "python.exe", ["C:\\Python312\\python.exe", "main.py", "--loop"])
    p_orch = _FakeProc(1003, "python.exe", ["python.exe", "run_market_orchestrator.py"])
    p_ui = _FakeProc(1004, "python.exe", ["python.exe", "run_ui.py", "--port", "8050"])
    p_other = _FakeProc(1005, "python.exe", ["python.exe", "domain.py", "--loop"])
    p_inline = _FakeProc(1006, "python.exe", ["python.exe", "-c", "main.py --loop"])

    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [p_me, p_wrap, p_child, p_orch, p_ui, p_other, p_inline])
    monkeypatch.setattr(psutil, "wait_procs", lambda procs, timeout=3.0: ([p_wrap], [p_child]))

    stopped = dm.stop_tracker_processes(timeout=1.0)
    assert stopped == [1001, 1002]
    assert not p_me.terminated and not p_me.killed
    assert p_wrap.terminated and not p_wrap.killed
    assert p_child.terminated and p_child.killed
    assert not p_orch.terminated and not p_ui.terminated
    assert not p_other.terminated and not p_inline.terminated

    # Managed state.TRACKER_PROCESS pid is included even if psutil no longer lists it
    managed = MagicMock()
    managed.pid = 2001
    managed.poll.return_value = None
    monkeypatch.setattr(state, "TRACKER_PROCESS", managed)
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: [])
    assert dm.stop_tracker_processes(timeout=1.0) == [2001]
    managed.terminate.assert_called_once()


def test_stop_all_daemons_calls_stop_tracker_processes(monkeypatch):
    called = []
    monkeypatch.setattr(dm, "_in_pytest", lambda: False)
    monkeypatch.setattr(dm, "stop_etf_flow_processes", lambda: None)
    monkeypatch.setattr(dm, "stop_notifier_processes", lambda: None)
    monkeypatch.setattr(dm, "stop_tracker_processes", lambda timeout=3.0: called.append(timeout) or [123])
    monkeypatch.setattr("src.ui.services.today_service.stop_today_service", lambda: None)
    dm.stop_all_daemons()
    assert called == [3.0]


def test_stop_orchestrator_reuses_stop_tracker_processes(monkeypatch):
    monkeypatch.setattr(dm, "find_running_tracker_pid", lambda: 1001)
    monkeypatch.setattr(dm, "append_log", MagicMock())
    called = []
    monkeypatch.setattr(dm, "stop_tracker_processes", lambda timeout=5.0: called.append(timeout) or [1001, 1002])
    assert dm.stop_orchestrator() == {"status": "stopped"}
    assert called == [5.0]
