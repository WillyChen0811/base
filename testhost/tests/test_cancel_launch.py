"""cancel 早于任务真正启动（还没写 out/pid）时不许再启动；full_log 原样给整份日志。Mac 端入口，本机假 TH。"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import client  # noqa: E402

TASKS = {
    "mark": {"cmd": ["sh", "-c", "echo started >\"$0\"", "{run}/started"]},
    "long": {"cmd": [sys.executable, "-c", "[print(f'line {i:04d}') for i in range(1000)]"]},
}


@pytest.fixture
def th(tmp_path, monkeypatch):
    r = tmp_path / "toy"
    r.mkdir()
    (r / "testhost.json").write_text(json.dumps({"python": "3.12", "pip": [], "tasks": TASKS}))
    git = ["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "i"]):
        subprocess.run(git + args, check=True, capture_output=True)
    root = tmp_path / "th"
    monkeypatch.setenv("TESTHOST_LOCAL", str(root))
    monkeypatch.setenv("TESTHOST_ENV_STUB", sys.prefix)
    tr = client.Transport("x", "x")
    sha = client.resolve(r, "HEAD")
    tr.call("sync toy", stdin=client.make_bundle(r, sha, []))
    tr.call(f"prepare r1 toy={sha} --env testhost.json")
    return tr, root


def _finished(tr):
    for _ in range(100):
        st = tr.call("status r1")
        if st["finished"]:
            return st
        time.sleep(0.1)
    raise AssertionError(st)


def _assert_never_started(tr, run_dir):
    st = _finished(tr)
    time.sleep(0.5)
    assert st["state"] == "cancelled" and not (run_dir / "started").exists()
    assert (run_dir / "out/cancelled").exists()
    assert tr.call("cancel r1")["state"] == "cancelled"     # 再停一次照实说是取消的


def test_cancel_before_run_arrives(th):
    tr, root = th
    assert tr.call("cancel r1")["state"] == "cancelled"
    assert tr.call("status r1")["state"] == "cancelled"
    assert tr.call("run r1 toy --task mark")["started"] is False
    _assert_never_started(tr, root / "runs/r1")


def test_cancel_while_run_is_preparing_to_launch(th):
    """run 已进入入口、还没写 pid 时来了 cancel：用假 python 在解析任务那一步插进一次真的 cancel。"""
    tr, root = th
    shim = root / "miniforge/bin/python"
    shim.parent.mkdir(parents=True)
    shim.write_text(f"""#!/bin/bash
case "$*" in *"/out/outputs"*)
  SSH_ORIGINAL_COMMAND="cancel r1" TESTHOST_HOME="{root}" bash "{client.ENTRY}" >"{root}/cancel.json" 2>&1 ;;
esac
exec "{sys.executable}" "$@"
""")
    shim.chmod(0o755)
    try:
        tr.call("run r1 toy --task mark")
    except client.THError:
        pass                                    # cancel 可能连同解析任务的子进程一起结束
    assert (root / "runs/r1/cancel").exists()
    _assert_never_started(tr, root / "runs/r1")


def test_full_log_is_whole_and_fetch_keeps_tail(th, tmp_path):
    tr, root = th
    tr.call("run r1 toy --task long")
    _finished(tr)
    tr.download("full_log r1", tmp_path / "full.log")
    data = (tmp_path / "full.log").read_bytes()
    assert data == (root / "runs/r1/out/log").read_bytes()
    lines = data.decode().splitlines()
    assert (lines[0], lines[-1], len(lines)) == ("line 0000", "line 0999", 1000)
    with pytest.raises(client.THError, match="没有这个 run"):
        tr.download("full_log nope", tmp_path / "none.log")
    assert not list(tmp_path.glob("none.log*"))
