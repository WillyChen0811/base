"""pybase.wechat.keycapture —— 从微信进程里截获账号主密钥（仅限本机、本人账号）。

参考 wang2032/wechat-macos-reverse (MIT) 的做法：微信 4.x 在 macOS 上用
`sqlite3_key(db, key, 32)` 把账号级 32 字节主密钥交给 SQLCipher，密钥不落盘，
只能在它被派生出来的那一刻从进程里截获。拦截点是 CommonCrypto 的
`CCKeyDerivationPBKDF`（微信用它做 PBKDF2-HMAC-SHA512、iter=256000，派生出
32 字节口令），配套的 interpose dylib 源码见同目录 `hook/wxhook.c`。

流程拆成四步，每步都可单独调用、都返回结构化结果（`StepResult`），方便上层
（如设置页「获取密钥」按钮）分步驱动并把人话说明展示给用户：

    compile_hook(out_dir)                  编译 wxhook.c 成 arm64e dylib
    prepare_app(dest_dir)                   克隆微信副本并只对副本重签名
    launch(app_copy, dylib, out_file)       带环境变量启动副本
    wait_for_key(out_file, verify_db, ...)  轮询输出文件 + 校验候选密钥

`capture()` 是把以上串成一步的高层入口。密钥只经返回值交给调用方，本模块
自己不落盘、不写日志；中间产物（dylib、重签名副本、密钥候选文件）用完按需
清理。

已知限制（详见参考项目 docs/REVERSE_ENGINEERING.md §3.1、docs/USAGE.md）：
- 只在 Apple Silicon（arm64e）+ SIP disabled 时可行；
- 必须对微信副本做 ad-hoc 重签名并加 `disable-library-validation` /
  `allow-dyld-environment-variables` 两条 entitlements，原装 `/Applications/
  WeChat.app` 全程不动；
- 微信升级可能改变 PBKDF2 参数或密钥语义，届时本模块的筛选特征需要跟着更新。
"""

from __future__ import annotations

import dataclasses
import os
import plistlib
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

WXHOOK_SOURCE = Path(__file__).parent / "hook" / "wxhook.c"
DEFAULT_WECHAT_APP = Path("/Applications/WeChat.app")
APP_COPY_NAME = "WeChatHook.app"
DYLIB_NAME = "wxhook.dylib"
OUT_FILE_NAME = "wxkey.out"

# 参考项目 docs/entitlements.wx.plist.example：副本要加这两条才能加载未签名的
# interpose dylib、并把 DYLD_INSERT_LIBRARIES 之类的环境变量透传给自己。
_EXTRA_ENTITLEMENTS = {
    "com.apple.security.cs.disable-library-validation": True,
    "com.apple.security.cs.allow-dyld-environment-variables": True,
}

# 原装微信是 App Store 版，entitlements 里带着一批"受限"项：它们要么绑定描述文件 /
# Apple 证书（application-identifier、team-identifier、app-groups、keychain 组、
# com.apple.developer.*），要么把进程关进沙盒容器（app-sandbox）。副本用 ad-hoc(-s -)
# 重签时既没证书也没描述文件，内核(AMFI)一看到这些授权就判签名无效，启动即 SIGKILL
# （Taskgated Invalid Signature）。所以重签前把它们剥掉——剥掉沙盒后副本以真实路径读
# 账号目录即可，不需要容器映射；网络、文件读写之类的非受限项保留，登录/解库照常。
_DROP_ENTITLEMENT_KEYS = frozenset({
    "application-identifier",
    "com.apple.application-identifier",
    "com.apple.developer.team-identifier",
    "keychain-access-groups",
    "com.apple.security.app-sandbox",
    "com.apple.security.application-groups",
})
_DROP_ENTITLEMENT_PREFIXES = (
    "com.apple.developer.",
    "com.apple.security.application-groups",
)


class KeyCaptureError(Exception):
    """取钥流程里不归某一步的意外情况。"""


@dataclasses.dataclass
class StepResult:
    """每一步的结构化结果：`ok` 给程序判断，`message` 是给人看的中文说明。"""

    ok: bool
    message: str
    data: dict = dataclasses.field(default_factory=dict)


def compile_hook(out_dir, *, cc: str = "clang") -> StepResult:
    """用 clang 把 wxhook.c 编成 arm64e dylib 并 ad-hoc 签名。

    架构参数、链接框架照参考项目 Makefile 的 `wxhook.dylib` 规则：微信主程序是
    arm64e，interpose 要求 dylib 同架构；CommonCrypto 的符号来自
    CoreFoundation。cc 不在 PATH 里就报清楚的错（装 Xcode Command Line
    Tools：`xcode-select --install`）。
    """
    if shutil.which(cc) is None:
        return StepResult(False, f"没找到 {cc}，先装 Xcode 命令行工具：xcode-select --install")

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dylib_path = out_dir / DYLIB_NAME

    compile_cmd = [
        cc, "-O2", "-arch", "arm64e", "-dynamiclib",
        "-o", str(dylib_path), str(WXHOOK_SOURCE),
        "-framework", "CoreFoundation",
    ]
    proc = subprocess.run(compile_cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return StepResult(False, f"编译 wxhook.c 失败：{proc.stderr.strip()}",
                           {"cmd": compile_cmd, "stderr": proc.stderr})

    sign_cmd = ["codesign", "-f", "-s", "-", str(dylib_path)]
    sign = subprocess.run(sign_cmd, capture_output=True, text=True)
    if sign.returncode != 0:
        return StepResult(False, f"dylib 签名失败：{sign.stderr.strip()}", {"cmd": sign_cmd})

    return StepResult(True, "取钥工具编译完成", {"dylib": str(dylib_path)})


def _inject_entitlements(plist_bytes: bytes) -> bytes:
    data = plistlib.loads(plist_bytes)
    for key in list(data):
        if key in _DROP_ENTITLEMENT_KEYS or key.startswith(_DROP_ENTITLEMENT_PREFIXES):
            del data[key]
    data.update(_EXTRA_ENTITLEMENTS)
    return plistlib.dumps(data)


def prepare_app(dest_dir, *, source_app=None, entitlements_plist=None) -> StepResult:
    """把官方 WeChat.app 克隆一份到 dest_dir，只对副本做 ad-hoc 重签名。

    原装 `source_app` 全程只读（克隆用 `cp -cR`，读 entitlements 用
    `codesign -d --entitlements :-`），重签名（`codesign -f -s -`）只施加在
    副本的可执行文件上，绝不碰原装 app。

    entitlements_plist 给一个现成的 plist 文件路径就直接用；不给就现读原装
    app 的 entitlements 再叠加两条禁用库校验/允许 DYLD 环境变量（参考项目
    docs/entitlements.wx.plist.example 的做法）。
    """
    if source_app is None:
        source_app = DEFAULT_WECHAT_APP  # 引用模块全局，测试可通过 monkeypatch 这个名字换源
    source_app = Path(source_app)
    if not source_app.exists():
        return StepResult(False, f"没找到 {source_app}，这一步要求本机已安装官方微信")

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    app_copy = dest_dir / APP_COPY_NAME
    if app_copy.exists():
        shutil.rmtree(app_copy)

    cp_cmd = ["cp", "-cR", str(source_app), str(app_copy)]
    cp = subprocess.run(cp_cmd, capture_output=True, text=True)
    if cp.returncode != 0:
        return StepResult(False, f"克隆微信副本失败：{cp.stderr.strip()}", {"cmd": cp_cmd})

    # 克隆会连带原装 app 的隔离属性（com.apple.quarantine 等），Gatekeeper 据此把副本判为
    # 「已损坏」。剥掉副本自己的扩展属性（只动副本，原装不碰）；剥不掉也不致命，继续往下，
    # 最终以能否正常启动为准。
    subprocess.run(["xattr", "-cr", str(app_copy)], capture_output=True, text=True)

    tmp_plist_path = None
    plist_path = entitlements_plist
    if plist_path is None:
        dump_cmd = ["codesign", "-d", "--entitlements", ":-", str(source_app)]
        dumped = subprocess.run(dump_cmd, capture_output=True)
        if dumped.returncode != 0 or not dumped.stdout.strip():
            return StepResult(False, f"读不到原装微信的 entitlements：{dumped.stderr.decode(errors='replace').strip()}",
                               {"cmd": dump_cmd})
        try:
            merged = _inject_entitlements(dumped.stdout)
        except Exception as exc:  # noqa: BLE001 — plist 解析失败也要给人话说明
            return StepResult(False, f"entitlements 解析失败：{exc}")
        tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".plist", delete=False)
        tmp.write(merged)
        tmp.close()
        tmp_plist_path = tmp.name
        plist_path = tmp_plist_path

    # 只对副本的主可执行文件做 ad-hoc 重签（参考项目 wang2032 的做法；苹果 DTS 也建议
    # entitlements 只加在主程序上）。**绝不用 --deep**：微信那些嵌套 framework/helper 本来
    # 带着苹果的有效签名，--deep 会把它们一并换成 ad-hoc，反而让签名在 exec 阶段就无效
    # （Taskgated Invalid Signature，进程被 SIGKILL）。保留嵌套签名 + 主程序 ad-hoc +
    # disable-library-validation，才是能注入 dylib 又能启动的组合。隔离属性已在上面 xattr
    # 剥掉，避免 Gatekeeper 判「已损坏」/触发 App Translocation。原装 app 全程不碰。
    wechat_bin = app_copy / "Contents" / "MacOS" / "WeChat"
    sign_cmd = ["codesign", "-f", "-s", "-", "--entitlements", str(plist_path), str(wechat_bin)]
    sign = subprocess.run(sign_cmd, capture_output=True, text=True)
    if tmp_plist_path is not None:
        try:
            os.unlink(tmp_plist_path)
        except OSError:
            pass
    if sign.returncode != 0:
        return StepResult(False, f"副本重签名失败：{sign.stderr.strip()}", {"cmd": sign_cmd})

    return StepResult(True, "副本已就位并重签名，原装 App 未改动", {"app_copy": str(app_copy)})


def launch(app_copy, dylib, out_file) -> StepResult:
    """带 DYLD_INSERT_LIBRARIES 和 PYBASE_WXKEY_OUT 启动微信副本。

    启动前把 out_file 建好并显式 chmod 0600（不依赖子进程里 open() 时的
    umask），确保密钥候选文件从一开始就不可被其他用户读取。返回的
    `data["process"]` 是 `subprocess.Popen` 句柄，调用方可用它查状态 /
    结束掉这次登录用的副本。
    """
    app_copy = Path(app_copy)
    wechat_bin = app_copy / "Contents" / "MacOS" / "WeChat"
    if not wechat_bin.exists():
        return StepResult(False, f"副本里没有可执行文件：{wechat_bin}")

    out_file = Path(out_file)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.touch(exist_ok=True)
    os.chmod(out_file, 0o600)

    env = dict(os.environ)
    env["DYLD_INSERT_LIBRARIES"] = str(dylib)
    env["PYBASE_WXKEY_OUT"] = str(out_file)

    try:
        process = subprocess.Popen(
            [str(wechat_bin)], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        return StepResult(False, f"启动副本失败：{exc}")

    return StepResult(
        True,
        f"副本已启动（pid={process.pid}），请在弹出的微信窗口里登录目标账号",
        {"process": process, "pid": process.pid},
    )


def _parse_candidate(line: str) -> Optional[tuple[str, str]]:
    line = line.strip()
    if not line.startswith("pw="):
        return None
    fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
    pw = fields.get("pw")
    salt = fields.get("salt")
    if not pw or len(pw) != 64:
        return None
    return pw, salt or ""


def wait_for_key(out_file, verify_db, *, cancel: Optional[threading.Event] = None,
                  timeout: float = 300.0, poll_interval: float = 1.0) -> StepResult:
    """轮询 out_file，读到候选就用 `pybase.wechat.sqlcipher.verify_key` 校验。

    只有校验通过才算成功；校验不通过的候选继续等下一条（同一进程里偶尔会有
    别的调用撞上筛选特征）。cancel 是 `threading.Event`，置位后立刻返回失败
    （不算超时也不算校验失败，`data["cancelled"]` 为真）。
    """
    from pybase.wechat.sqlcipher import verify_key  # 延迟导入：T1 的接口，契约见模块文档

    out_file = Path(out_file)
    deadline = time.monotonic() + timeout
    seen_lines: set[str] = set()
    tried = 0

    while True:
        if cancel is not None and cancel.is_set():
            return StepResult(False, "已取消", {"cancelled": True, "tried": tried})

        if out_file.exists():
            try:
                lines = out_file.read_text(errors="replace").splitlines()
            except OSError:
                lines = []
            for line in lines:
                if line in seen_lines:
                    continue
                seen_lines.add(line)
                candidate = _parse_candidate(line)
                if candidate is None:
                    continue
                key_hex, salt_hex = candidate
                tried += 1
                try:
                    key_bytes = bytes.fromhex(key_hex)
                except ValueError:
                    continue
                try:
                    ok = bool(verify_key(verify_db, key_bytes))
                except Exception:  # noqa: BLE001 — 校验异常当这条不通过，别误报成功
                    ok = False
                if ok:
                    return StepResult(
                        True, "密钥已获取并校验通过",
                        {"key_hex": key_hex, "key": key_bytes, "salt_hex": salt_hex},
                    )

        if time.monotonic() >= deadline:
            break
        if cancel is not None:
            cancel.wait(poll_interval)
        else:
            time.sleep(poll_interval)

    if cancel is not None and cancel.is_set():
        return StepResult(False, "已取消", {"cancelled": True, "tried": tried})
    if tried:
        return StepResult(False, f"超时：抓到 {tried} 个候选密钥，但都没通过校验", {"tried": tried})
    return StepResult(False, "超时：还没抓到候选密钥，请确认已在弹出的微信窗口里登录", {"tried": 0})


def _pick_verify_db(account_dir: Path) -> Optional[Path]:
    """校验库优先挑小库：session.db 最小且每账号都有。"""
    db_storage = Path(account_dir) / "db_storage"
    if not db_storage.exists():
        return None
    preferred = db_storage / "session" / "session.db"
    if preferred.exists():
        return preferred
    candidates = sorted(
        (p for p in db_storage.rglob("*.db") if p.is_file()),
        key=lambda p: p.stat().st_size,
    )
    return candidates[0] if candidates else None


def _cleanup(work_dir: Path, *, remove_root: bool) -> None:
    app_copy = work_dir / APP_COPY_NAME
    if app_copy.exists():
        shutil.rmtree(app_copy, ignore_errors=True)
    for name in (DYLIB_NAME, OUT_FILE_NAME):
        path = work_dir / name
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
    if remove_root:
        shutil.rmtree(work_dir, ignore_errors=True)


def capture(account_dir=None, *, work_dir=None,
            progress: Optional[Callable[[str, str], None]] = None,
            cancel: Optional[threading.Event] = None,
            timeout: float = 300.0) -> dict:
    """把 compile_hook → prepare_app → launch → wait_for_key 串成一个高层入口。

    account_dir 不给就用 `pybase.wechat.find_accounts()` 列出的第一个账号
    （有多个账号时请调用方先选好再传进来，本函数不猜）；校验库是该账号目录
    下挑出来的小库（见 `_pick_verify_db`）。work_dir 是编译产物/副本/候选
    密钥文件的落脚目录，不给就用临时目录（结束时整个删掉；调用方自己给了
    work_dir 则只清理其中的中间产物，目录本身留给调用方处理）。
    progress(phase, message) 在每一步开始时回调一次，phase 取值
    `locate`/`compile`/`prepare`/`launch`/`wait`/`done`，message 是给人看的
    中文说明。

    返回 `{"ok": bool, "key_hex": str|None, "account": str|None,
    "error": str|None}`：密钥只经这个返回值交给调用方，本函数不落盘、
    不写日志；中间产物（dylib、重签名副本、候选密钥文件）结束前按需清理。
    """

    def report(phase: str, message: str) -> None:
        if progress is not None:
            progress(phase, message)

    own_work_dir = work_dir is None
    work_dir = Path(work_dir) if work_dir is not None else Path(tempfile.mkdtemp(prefix="pybase-wxkey-"))

    process = None
    try:
        report("locate", "定位微信账号目录…")
        try:
            from pybase.wechat import find_accounts  # T1 的接口，账号目录定位与之一致
        except ImportError as exc:
            return {"ok": False, "key_hex": None, "account": None,
                    "error": f"找不到账号目录定位接口 pybase.wechat.find_accounts：{exc}"}

        accounts = find_accounts()
        if account_dir is None:
            if not accounts:
                return {"ok": False, "key_hex": None, "account": None, "error": "本机没找到微信账号目录"}
            account_dir = accounts[0]
        account_dir = Path(account_dir)

        verify_db = _pick_verify_db(account_dir)
        if verify_db is None:
            return {"ok": False, "key_hex": None, "account": str(account_dir),
                     "error": f"账号目录下没找到可校验的库：{account_dir}"}

        report("compile", "编译取钥工具…")
        step = compile_hook(work_dir)
        if not step.ok:
            return {"ok": False, "key_hex": None, "account": str(account_dir), "error": step.message}
        dylib = step.data["dylib"]

        report("prepare", "克隆并重签名微信副本（原装 App 不动）…")
        step = prepare_app(work_dir)
        if not step.ok:
            return {"ok": False, "key_hex": None, "account": str(account_dir), "error": step.message}
        app_copy = step.data["app_copy"]

        out_file = work_dir / OUT_FILE_NAME
        report("launch", "启动微信副本，请在弹出的窗口里登录一次…")
        step = launch(app_copy, dylib, out_file)
        if not step.ok:
            return {"ok": False, "key_hex": None, "account": str(account_dir), "error": step.message}
        process = step.data["process"]

        report("wait", "等待登录并校验密钥…")
        step = wait_for_key(out_file, verify_db, cancel=cancel, timeout=timeout)
        if not step.ok:
            return {"ok": False, "key_hex": None, "account": str(account_dir), "error": step.message}

        report("done", "密钥已获取并校验通过")
        return {"ok": True, "key_hex": step.data["key_hex"], "account": str(account_dir), "error": None}
    finally:
        if process is not None:
            try:
                process.terminate()
            except Exception:  # noqa: BLE001 — 清理阶段不因为进程已经没了而报错
                pass
        _cleanup(work_dir, remove_root=own_work_dir)
