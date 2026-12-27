"""开跑前排队：假传输，不连测试机。"""
import subprocess
import threading
import time

import pytest

import client


class Host:
    """running 依次取 counts，取完用最后一个。"""

    def __init__(self, tmp_path, *counts, windows=False):
        self.local, self.windows, self.counts, self.calls = str(tmp_path), windows, list(counts), []

    def call(self, command, timeout=None):
        self.calls.append(command.split()[0])
        if command == "ping":
            n = self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]
            if isinstance(n, Exception):
                raise n
            return {"running": n}
        return {}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setenv("TESTHOST_QUEUE_POLL", "0.01")


def test_waits_until_free(tmp_path, capsys):
    host, seen = Host(tmp_path, 3, client.THError("断开"), 2, 1), []
    client.launch_when_free(host, "r1", "run r1", before_run=seen.append)
    assert host.calls == ["ping"] * 4 + ["run"] and seen == ["r1"]
    assert capsys.readouterr().out.count("排队中") == 1          # 每分钟最多一行


@pytest.mark.parametrize("windows,running,queued", [(False, 1, False), (False, 2, True),
                                                    (True, 0, False), (True, 1, True)])
def test_limits(tmp_path, windows, running, queued):
    notes = []
    client.launch_when_free(Host(tmp_path, running, 0, windows=windows), "r", "run r",
                            queue_wait=lambda note, _: notes.append(note))
    assert bool(notes) == queued


def test_give_up_and_cancel_never_launch(tmp_path, monkeypatch):
    class Cancel(Exception):
        pass

    def cancel(*_):
        raise Cancel
    host = Host(tmp_path, 2)
    with pytest.raises(Cancel):
        client.launch_when_free(host, "r", "run r", queue_wait=cancel)
    monkeypatch.setenv("TESTHOST_QUEUE_WAIT", "0.05")
    with pytest.raises(client.QueueTimeout, match="没有开跑") as e:
        client.launch_when_free(host, "r", "run r")
    assert e.value.code == "queue_timeout" and "run" not in host.calls


def test_simultaneous_launches_respect_limit(tmp_path):
    running, peak = [], []

    class Shared(Host):
        def call(self, command, timeout=None):
            if command == "ping":
                n = len(running)
                time.sleep(0.02)
                return {"running": n}
            running.append(command)
            peak.append(len(running))
            threading.Timer(0.2, running.pop).start()
            return {}
    threads = [threading.Thread(target=client.launch_when_free, args=(Shared(tmp_path, 0), f"r{i}", f"run r{i}"))
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(peak) == 4 and max(peak) == 2


def test_held_lock_waits_cancellably(tmp_path, monkeypatch):
    class Cancel(Exception):
        pass

    def cancel(*_):
        raise Cancel
    host = Host(tmp_path, 0)
    with client.launch_lock(host, "studio") as locked:
        assert locked
        with pytest.raises(Cancel):
            client.launch_when_free(host, "r", "run r", queue_wait=cancel)
        monkeypatch.setenv("TESTHOST_QUEUE_WAIT", "0.05")
        with pytest.raises(client.QueueTimeout):
            client.launch_when_free(host, "r", "run r")
    assert host.calls == []
    client.launch_when_free(host, "r", "run r")
    assert host.calls == ["ping", "run"]


def test_launch_timeout_is_not_resent(tmp_path):
    class Slow(Host):
        def call(self, command, timeout=None):
            if command == "ping":
                return super().call(command)
            self.calls.append("run")
            raise subprocess.TimeoutExpired("ssh", timeout)
    host = Slow(tmp_path, 0)
    with pytest.raises(client.THError, match="r9 可能已开跑"):
        client.launch_when_free(host, "r9", "run r9")
    assert host.calls == ["ping", "run"]
