"""pybase.wechat.keycapture 的离线测试。

本机/测试机既没有真实微信也没有真实数据，所以只测两类东西：

1. `wxhook.c` 能被 clang 编译通过（测试机有 clang 就真编一次，没有就跳过并说明）。
2. `keycapture` 各步骤在**假命令环境**下的编排逻辑：monkeypatch `subprocess`，
   只核对参数拼装、只碰副本不碰原装、out_file 权限 0600、cancel 生效、
   校验失败不误报成功——不依赖任何真实微信进程或数据。

T1 的 `pybase.wechat.sqlcipher.verify_key` 和 `pybase.wechat.find_accounts`
如果还没就位，就在这里用 `sys.modules` 塞一个小 stub 顶替；`keycapture.py`
本身仍按真实签名调用，不因为测试环境而改接口。
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # base/py
sys.path.insert(0, REPO)

from pybase.wechat import keycapture  # noqa: E402


def _stub_sqlcipher(verify_result_or_fn):
    """往 sys.modules 塞一个假的 pybase.wechat.sqlcipher，提供 verify_key。"""
    mod = types.ModuleType("pybase.wechat.sqlcipher")
    if callable(verify_result_or_fn) and not isinstance(verify_result_or_fn, bool):
        mod.verify_key = verify_result_or_fn
    else:
        mod.verify_key = lambda db_path, key: verify_result_or_fn
    sys.modules["pybase.wechat.sqlcipher"] = mod
    return mod


@pytest.fixture(autouse=True)
def _clean_sqlcipher_stub():
    yield
    sys.modules.pop("pybase.wechat.sqlcipher", None)


# ---------------------------------------------------------------------------
# 1. wxhook.c 真编译（有 clang 才跑）
# ---------------------------------------------------------------------------

def test_wxhook_c_能被_clang_编译():
    cc = shutil.which("clang") or shutil.which("cc")
    if cc is None:
        pytest.skip("本机没有 clang/cc，跳过真实编译（Mac 上有 Xcode 命令行工具时会跑这条）")

    # 非 macOS 没有 CommonCrypto/CommonKeyDerivation.h，也跳过并说明
    proc_probe = subprocess.run(
        [cc, "-E", "-x", "c", "-"],
        input="#include <CommonCrypto/CommonKeyDerivation.h>\n",
        capture_output=True, text=True,
    )
    if proc_probe.returncode != 0:
        pytest.skip("本机没有 CommonCrypto 头文件（非 macOS），跳过真实编译")

    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "wxhook.dylib")
        cmd = [cc, "-O2", "-dynamiclib", "-o", out, str(keycapture.WXHOOK_SOURCE),
               "-framework", "CoreFoundation"]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert os.path.exists(out)


# ---------------------------------------------------------------------------
# 2. compile_hook 编排
# ---------------------------------------------------------------------------

def test_compile_hook_没有clang时报清楚的错(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    result = keycapture.compile_hook(tmp_path, cc="clang")
    assert result.ok is False
    assert "clang" in result.message


def test_compile_hook_假命令下参数拼装正确(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/clang")
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = keycapture.compile_hook(tmp_path)
    assert result.ok is True
    assert result.data["dylib"].endswith("wxhook.dylib")

    compile_cmd, sign_cmd = calls
    assert compile_cmd[0] == "clang"
    assert "-arch" in compile_cmd and "arm64e" in compile_cmd
    assert str(keycapture.WXHOOK_SOURCE) in compile_cmd
    assert "-framework" in compile_cmd and "CoreFoundation" in compile_cmd
    assert sign_cmd[:3] == ["codesign", "-f", "-s"]


def test_compile_hook_编译失败时ok为假(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/clang")
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = keycapture.compile_hook(tmp_path)
    assert result.ok is False
    assert "boom" in result.message


# ---------------------------------------------------------------------------
# 3. prepare_app：只碰副本，不碰原装
# ---------------------------------------------------------------------------

def test_inject_entitlements_剥掉受限项保留注入项和非受限项():
    import plistlib
    orig = plistlib.dumps({
        "application-identifier": "TEAM.com.tencent.xinWeChat",
        "com.apple.developer.team-identifier": "TEAM",
        "com.apple.developer.associated-domains": ["x"],
        "keychain-access-groups": ["TEAM.com.tencent.xinWeChat"],
        "com.apple.security.app-sandbox": True,
        "com.apple.security.application-groups": ["group.com.tencent.xinWeChat"],
        "com.apple.security.network.client": True,
        "com.apple.security.files.user-selected.read-write": True,
    })
    out = plistlib.loads(keycapture._inject_entitlements(orig))
    # 受限/绑描述文件/沙盒项必须剥掉——否则 ad-hoc 签名被 AMFI 判无效，启动即 SIGKILL
    for k in ("application-identifier", "com.apple.developer.team-identifier",
              "com.apple.developer.associated-domains", "keychain-access-groups",
              "com.apple.security.app-sandbox", "com.apple.security.application-groups"):
        assert k not in out, f"{k} 应被剥掉"
    # 注入的两条必须在
    assert out["com.apple.security.cs.disable-library-validation"] is True
    assert out["com.apple.security.cs.allow-dyld-environment-variables"] is True
    # 非受限能力保留，登录/解库照常
    assert out["com.apple.security.network.client"] is True
    assert out["com.apple.security.files.user-selected.read-write"] is True


def test_prepare_app_原装不存在时报清楚的错(tmp_path):
    result = keycapture.prepare_app(tmp_path, source_app=tmp_path / "NoSuchApp.app")
    assert result.ok is False
    assert "没找到" in result.message


def test_prepare_app_只碰副本不碰原装(tmp_path, monkeypatch):
    source_app = tmp_path / "WeChat.app"
    (source_app / "Contents" / "MacOS").mkdir(parents=True)
    (source_app / "Contents" / "MacOS" / "WeChat").write_text("fake-binary")

    dest_dir = tmp_path / "work"
    calls = []

    sample_plist = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>com.apple.security.app-sandbox</key><true/>
</dict></plist>"""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "cp":
            # 真实模拟一次克隆，后面重签名要在这个路径上找到可执行文件
            app_copy = tmp_path / "work" / "WeChatHook.app"
            shutil.copytree(source_app, app_copy)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "codesign" and ":-" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=sample_plist, stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = keycapture.prepare_app(dest_dir, source_app=source_app)
    assert result.ok is True, result.message

    app_copy = dest_dir / "WeChatHook.app"
    assert str(app_copy) == result.data["app_copy"]

    # 原装目录本身必须原样不变（没有被任何命令以可写方式触碰）
    assert (source_app / "Contents" / "MacOS" / "WeChat").read_text() == "fake-binary"

    # 克隆命令的目标是副本路径，不是覆盖原装
    cp_call = next(c for c in calls if c[0] == "cp")
    assert str(source_app) in cp_call
    assert str(app_copy) in cp_call

    # 唯一一次真正“签名改写”（-f）只施加在副本的可执行文件上
    sign_calls = [c for c in calls if c[0] == "codesign" and "-f" in c]
    assert len(sign_calls) == 1
    assert str(app_copy) in sign_calls[0][-1] or str(app_copy / "Contents" / "MacOS" / "WeChat") in sign_calls[0]
    for c in sign_calls:
        assert str(source_app) not in " ".join(c)

    # 读 entitlements 那次是只读操作（没有 -f），且确实读的是原装
    dump_calls = [c for c in calls if c[0] == "codesign" and "-f" not in c]
    assert any(str(source_app) in c for c in dump_calls)


def test_prepare_app_重签名失败时ok为假(tmp_path, monkeypatch):
    source_app = tmp_path / "WeChat.app"
    (source_app / "Contents" / "MacOS").mkdir(parents=True)
    (source_app / "Contents" / "MacOS" / "WeChat").write_text("fake-binary")
    dest_dir = tmp_path / "work"

    sample_plist = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict></dict></plist>"""

    def fake_run(cmd, **kwargs):
        if cmd[0] == "cp":
            app_copy = tmp_path / "work" / "WeChatHook.app"
            shutil.copytree(source_app, app_copy)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "codesign" and ":-" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=sample_plist, stderr=b"")
        if cmd[0] == "codesign" and "-f" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="签名失败")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = keycapture.prepare_app(dest_dir, source_app=source_app)
    assert result.ok is False
    assert "签名失败" in result.message


# ---------------------------------------------------------------------------
# 4. launch：环境变量拼装 + out_file 权限
# ---------------------------------------------------------------------------

class _FakeProcess:
    def __init__(self, pid=4242):
        self.pid = pid
        self.terminated = False

    def terminate(self):
        self.terminated = True


def test_launch_环境变量与out_file权限(tmp_path, monkeypatch):
    app_copy = tmp_path / "WeChatHook.app"
    (app_copy / "Contents" / "MacOS").mkdir(parents=True)
    (app_copy / "Contents" / "MacOS" / "WeChat").write_text("fake-binary")

    dylib = tmp_path / "wxhook.dylib"
    out_file = tmp_path / "wxkey.out"

    captured_env = {}

    def fake_popen(cmd, env=None, **kwargs):
        captured_env.update(env or {})
        assert cmd == [str(app_copy / "Contents" / "MacOS" / "WeChat")]
        return _FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = keycapture.launch(app_copy, dylib, out_file)
    assert result.ok is True
    assert result.data["pid"] == 4242

    assert captured_env["DYLD_INSERT_LIBRARIES"] == str(dylib)
    assert captured_env["PYBASE_WXKEY_OUT"] == str(out_file)

    # out_file 必须已创建且权限恰好 0600
    assert out_file.exists()
    mode = stat.S_IMODE(out_file.stat().st_mode)
    assert mode == 0o600


def test_launch_副本缺可执行文件时报清楚的错(tmp_path):
    app_copy = tmp_path / "Empty.app"
    app_copy.mkdir()
    result = keycapture.launch(app_copy, tmp_path / "x.dylib", tmp_path / "out")
    assert result.ok is False
    assert "可执行文件" in result.message


# ---------------------------------------------------------------------------
# 5. wait_for_key：假 out_file + stub verify_key
# ---------------------------------------------------------------------------

def test_wait_for_key_校验通过才算成功(tmp_path):
    out_file = tmp_path / "wxkey.out"
    good_key = "aa" * 32
    out_file.write_text(f"pw={good_key} salt=" + "bb" * 16 + "\n")

    _stub_sqlcipher(True)

    result = keycapture.wait_for_key(out_file, tmp_path / "verify.db", timeout=2, poll_interval=0.05)
    assert result.ok is True
    assert result.data["key_hex"] == good_key
    assert result.data["key"] == bytes.fromhex(good_key)


def test_wait_for_key_校验不通过不会误报成功(tmp_path):
    out_file = tmp_path / "wxkey.out"
    bad_key = "cc" * 32
    out_file.write_text(f"pw={bad_key} salt=" + "dd" * 16 + "\n")

    _stub_sqlcipher(False)

    result = keycapture.wait_for_key(out_file, tmp_path / "verify.db", timeout=0.3, poll_interval=0.05)
    assert result.ok is False
    assert "候选" in result.message or "没抓到" in result.message


def test_wait_for_key_校验异常不会误报成功(tmp_path):
    out_file = tmp_path / "wxkey.out"
    out_file.write_text("pw=" + ("ee" * 32) + " salt=" + "ff" * 16 + "\n")

    def boom(db_path, key):
        raise RuntimeError("db 打不开")

    _stub_sqlcipher(boom)

    result = keycapture.wait_for_key(out_file, tmp_path / "verify.db", timeout=0.3, poll_interval=0.05)
    assert result.ok is False


def test_wait_for_key_cancel立即生效(tmp_path):
    out_file = tmp_path / "wxkey.out"  # 不存在也没关系，cancel 先于超时判定

    cancel = threading.Event()
    cancel.set()

    _stub_sqlcipher(True)

    t0 = time.monotonic()
    result = keycapture.wait_for_key(out_file, tmp_path / "verify.db", cancel=cancel,
                                      timeout=60, poll_interval=1)
    elapsed = time.monotonic() - t0

    assert result.ok is False
    assert result.data.get("cancelled") is True
    assert elapsed < 2  # 不应该等到 60 秒超时


def test_wait_for_key_cancel在等待中途生效(tmp_path):
    out_file = tmp_path / "wxkey.out"
    cancel = threading.Event()
    _stub_sqlcipher(False)  # 没有 key 行，靠轮询等待

    def flipper():
        time.sleep(0.1)
        cancel.set()

    t = threading.Thread(target=flipper)
    t.start()
    t0 = time.monotonic()
    result = keycapture.wait_for_key(out_file, tmp_path / "verify.db", cancel=cancel,
                                      timeout=60, poll_interval=0.05)
    elapsed = time.monotonic() - t0
    t.join()

    assert result.ok is False
    assert result.data.get("cancelled") is True
    assert elapsed < 2


# ---------------------------------------------------------------------------
# 6. capture：高层编排，全链路假命令
# ---------------------------------------------------------------------------

def test_capture_全链路假命令下成功并清理中间产物(tmp_path, monkeypatch):
    # 账号目录：带一个 session.db 作校验库
    account_dir = tmp_path / "wxid_example_0001"
    (account_dir / "db_storage" / "session").mkdir(parents=True)
    (account_dir / "db_storage" / "session" / "session.db").write_bytes(b"\x00" * 16)

    import pybase.wechat as wechat_pkg
    monkeypatch.setattr(wechat_pkg, "find_accounts", lambda: [account_dir], raising=False)

    good_key = "11" * 32
    _stub_sqlcipher(True)

    source_app = tmp_path / "WeChat.app"
    (source_app / "Contents" / "MacOS").mkdir(parents=True)
    (source_app / "Contents" / "MacOS" / "WeChat").write_text("fake-binary")
    monkeypatch.setattr(keycapture, "DEFAULT_WECHAT_APP", source_app)

    sample_plist = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict></dict></plist>"""

    work_dir = tmp_path / "work"

    def fake_run(cmd, **kwargs):
        if cmd[0] == "clang" or (cmd[0] in ("clang", "cc")):
            # compile_hook 的编译命令：真正落一个假 dylib 文件
            out_path = cmd[cmd.index("-o") + 1]
            os_makedirs_parent(out_path)
            with open(out_path, "wb") as f:
                f.write(b"fake-dylib")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "cp":
            app_copy = work_dir / "WeChatHook.app"
            shutil.copytree(source_app, app_copy)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "codesign" and ":-" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=sample_plist, stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def os_makedirs_parent(path):
        import os as _os
        _os.makedirs(_os.path.dirname(path), exist_ok=True)

    def fake_popen(cmd, env=None, **kwargs):
        # 启动即把候选密钥写进 out_file，模拟登录后钩子写出结果
        out_file = env["PYBASE_WXKEY_OUT"]
        with open(out_file, "a") as f:
            f.write(f"pw={good_key} salt=" + "22" * 16 + "\n")
        return _FakeProcess()

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/clang")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    seen_phases = []
    result = keycapture.capture(
        work_dir=work_dir,
        progress=lambda phase, msg: seen_phases.append(phase),
        timeout=5,
    )

    assert result == {
        "ok": True, "key_hex": good_key, "account": str(account_dir), "error": None,
    }
    assert seen_phases == ["locate", "compile", "prepare", "launch", "wait", "done"]

    # 中间产物清理：副本、dylib、候选密钥文件都应被删掉
    assert not (work_dir / "WeChatHook.app").exists()
    assert not (work_dir / "wxhook.dylib").exists()
    assert not (work_dir / "wxkey.out").exists()

    # 原装 app 全程不受影响
    assert (source_app / "Contents" / "MacOS" / "WeChat").read_text() == "fake-binary"


def test_capture_没有账号目录时返回清楚的错误(tmp_path, monkeypatch):
    import pybase.wechat as wechat_pkg
    monkeypatch.setattr(wechat_pkg, "find_accounts", lambda: [], raising=False)

    result = keycapture.capture(work_dir=tmp_path / "work")
    assert result["ok"] is False
    assert "账号" in result["error"]
