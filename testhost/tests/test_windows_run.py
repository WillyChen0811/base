"""windows.py 的取消标记与 full_log；在 Windows 和其他系统上都能跑（任务启动那一步换成假的）。"""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import windows  # noqa: E402


@pytest.fixture
def run(tmp_path, monkeypatch):
    d = tmp_path / "r1"
    (d / "out").mkdir(parents=True)
    (d / "spec").write_text(json.dumps(["k", {}]))
    monkeypatch.setattr(windows, "configuration",
                        lambda *_: dict(cmd=[sys.executable, "-c", "pass"], cwd=str(tmp_path), env={}, task="t"))
    monkeypatch.setattr(windows, "powershell", lambda script: pytest.fail("取消后不该启动任务"))
    return d


def test_cancel_before_launch(run):
    assert windows.action_run("cancel", run, [])["state"] == "cancelled"
    st = windows.status(run)
    assert (st["state"], st["finished"], st["exit"]) == ("cancelled", True, None)
    assert windows.action_run("run", run, [])["started"] is False
    st = windows.status(run)
    assert (st["state"], st["exit"]) == ("cancelled", 130) and not (run / "running").exists()


def test_supervisor_does_not_start_cancelled_task(run, monkeypatch):
    monkeypatch.setattr(windows.subprocess, "Popen", lambda *a, **k: pytest.fail("取消后不该启动任务"))
    (run / "cancel").touch()
    (run / "running").touch()
    windows.worker(run)
    assert windows.status(run)["state"] == "cancelled" and not (run / "running").exists()


def test_cancel_finished_run_stays_finished(run):
    (run / "out/exit").write_text("0")
    assert windows.action_run("cancel", run, [])["state"] == "finished"
    assert not (run / "cancel").exists()


def test_full_log_raw_bytes(run, monkeypatch):
    data = "".join(f"行 {i}\r\n" for i in range(1000)).encode("gbk")
    (run / "out/log").write_bytes(data)
    (run / "out/exit").write_text("0")
    sink = io.BytesIO()
    monkeypatch.setattr(windows.sys, "stdout", SimpleNamespace(buffer=sink))
    assert windows.action_run("full_log", run, []) is None
    assert sink.getvalue() == data
