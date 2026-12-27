"""windows.py 的取消标记与 full_log；在 Windows 和其他系统上都能跑（任务启动那一步换成假的）。"""
import io
import json
import subprocess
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


@pytest.mark.parametrize("cancelled", [True, False])
def test_released_child_checks_cancel_before_task(tmp_path, cancelled):
    """监督进程查过标记之后、子进程放行之前来的 cancel：子进程是真进程，任务命令是真命令。"""
    d = tmp_path / "r1"
    (d / "out").mkdir(parents=True)
    mark = d / "started"
    (d / "request").write_text(json.dumps(dict(
        cmd=[sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", str(mark)],
        cwd=str(tmp_path), env={}, task="t")))
    code = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import windows; "
            "sys.exit(windows.child(Path(sys.argv[2])))")
    child = subprocess.Popen([sys.executable, "-c", code, str(Path(windows.__file__).parent), str(d)],
                             stdin=subprocess.PIPE)
    if cancelled:
        (d / "cancel").touch()          # 子进程还在等放行信号
    child.communicate(b"1", timeout=60)
    assert child.returncode == (130 if cancelled else 0)
    assert mark.exists() is not cancelled and (d / "out/cancelled").exists() is cancelled
    (d / "out/exit").write_text(str(child.returncode))      # worker 按子进程退出码落盘
    assert windows.status(d)["state"] == ("cancelled" if cancelled else "finished")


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
