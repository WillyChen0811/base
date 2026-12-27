"""性能工作区：部署 JMeter、校验它有没有被动过、坏了能恢复。

**"性能工作区"与项目材料的 `work_dir` 是两个东西**，配置 key 也分开
(`perf_workspace` vs `work_dir`)。前者放 JMeter 与压测产物，后者放项目文件夹，
共用一个配置迟早会有人把压测的 jtl 导到项目目录里去。

目录形态：

    <性能工作区>/
    ├── jmeter/          从压缩包解压，**保持出厂状态**
    ├── scripts/         jmx / jtl / HTML 报告 / 日志
    └── .baseline.json   部署时生成的基线：每个文件的相对路径 + sha256

**基线是校验的全部依据**。部署时算一次存下来，体检时逐个比对，报三类：

  changed  内容变了（有人调过参数忘了改回来）
  missing  文件没了
  extra    多出来的文件——**只提示不算错**，装插件 jar 是正常操作

**JMeter 目录不因为改堆内存而变动**：堆参数走 `JVM_ARGS` 环境变量在启动那一刻传，
不去改 `bin/jmeter` 里的 HEAP。改文件的话每调一次参数就得重新体检一次，
而体检的意义正是"这份 JMeter 还是原装的"。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import zipfile
from typing import Dict, List, Optional

from . import env

BASELINE_NAME = ".baseline.json"
JMETER_DIR = "jmeter"
SCRIPTS_DIR = "scripts"


def temp_dir_reason(path: str) -> str:
    """工作区落在系统临时目录里 → 返回拒绝的理由，否则空串。

    **临时目录会被系统清掉**（macOS 定期清 /tmp，重启清 /var/folders 下的
    TMPDIR），而工作区里放的是部署好的 JMeter、脚本、每一次压测的 jtl 与报告、
    附表截图——几百 MB 的活，清掉了没有任何提示，用户下次打开只会看到"我的脚本
    都没了"。这类目录一眼看不出是临时的（`/var/folders/p4/…/T/perfws.x` 长得
    跟正经路径一样），所以由程序拦。

    **拦在设置与运行两处**：只拦设置的话，存量配置（已经指着 /tmp 的）永远拦不到，
    而那正是最危险的一份。搬迁的**源**不拦——从临时目录里把东西救出来正是要做的事。
    """
    if not path:
        return ""
    real = os.path.realpath(path)
    for root in _temp_roots():
        if real == root or real.startswith(root + os.sep):
            return (f"性能工作区不能放在系统临时目录里（{root}）。"
                    "那里的东西会被系统定期清掉，JMeter、脚本、压测结果和附表截图"
                    "会在没有任何提示的情况下消失。请换一个固定的目录。")
    return ""


def _temp_roots() -> List[str]:
    """这台机器上的临时目录。realpath 过——mac 上 /tmp 其实是 /private/tmp。"""
    cands = [tempfile.gettempdir(), "/tmp", "/private/tmp",
             "/var/tmp", "/private/var/tmp"]
    cands += [os.environ.get(k, "") for k in ("TMPDIR", "TEMP", "TMP")]
    out = []
    for c in cands:
        if not c:
            continue
        real = os.path.realpath(c).rstrip(os.sep)
        if real and real not in out:
            out.append(real)
    return out

# 解压后要给可执行位的文件（zip 里的权限位在 Windows 打的包里会丢）
_EXECUTABLE_HINTS = ("bin/jmeter", "bin/jmeter.sh", "bin/mirror-server",
                     "bin/shutdown.sh", "bin/stoptest.sh", "bin/heapdump.sh")


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _strip_top_dir(names: List[str]) -> Optional[str]:
    """压缩包如果整个套在一个顶层目录里，返回那个目录名。

    官方包是 `apache-jmeter-5.5/`，重打包过的可能叫 `Jmeter/`。解压时统一剥掉，
    落到我们自己的 `jmeter/`——**目录名不跟着压缩包走**，否则换个版本路径就变了，
    存下来的命令、脚本里的相对路径全得跟着改。
    """
    tops = {n.split("/", 1)[0] for n in names if n.strip()}
    return tops.pop() if len(tops) == 1 else None


def _launcher_name() -> str:
    """当前平台下 JMeter 的启动脚本名。"""
    return "jmeter.bat" if os.name == "nt" else "jmeter"


def _bundled_runtime_dir() -> str:
    """定位客户端随包内置的只读运行时目录（`perf_runtime/`）。

    优先读显式覆盖 `FILECORE_PERF_RUNTIME`（直接指向 `perf_runtime` 目录），
    其次 Electron 打包资源目录 `FILECORE_RESOURCES_DIR` 下的 `perf_runtime`。
    必须真的包含 `jmeter/bin/<launcher>` 才算数，否则返回空串。
    """
    candidates = []
    explicit = (os.environ.get("FILECORE_PERF_RUNTIME") or "").strip()
    if explicit:
        candidates.append(explicit)
    res_dir = (os.environ.get("FILECORE_RESOURCES_DIR") or "").strip()
    if res_dir:
        candidates.append(os.path.join(res_dir, "perf_runtime"))

    launcher = _launcher_name()
    for base in candidates:
        jmeter = os.path.join(base, JMETER_DIR)
        if os.path.isfile(os.path.join(jmeter, "bin", launcher)):
            return base
    return ""


def bundled_runtime_problem() -> str:
    """内置运行时在、但用不了时的原因（给界面说人话）；没问题或压根没内置返回空串。

    **Mac/Linux 上要看可执行位**：内置目录在 .app 里是只读的，运行时补不了；
    `bin/jmeter` 少了 +x，"文件在不在"照样成立、内置照样被选中，真起进程才
    `Permission denied`——那时报的是 JMeter 跑不起来，没人会往打包上想。
    """
    runtime_dir = _bundled_runtime_dir()
    if not runtime_dir or os.name == "nt":
        return ""
    jmeter = os.path.join(runtime_dir, JMETER_DIR)
    bad = [p for p in (os.path.join(jmeter, "bin", _launcher_name()),
                       os.path.join(env.bundled_home(jmeter) or os.path.join(jmeter, env.BUNDLED_DIR),
                                    "bin", "java"))
           if os.path.isfile(p) and not os.access(p, os.X_OK)]
    if bad:
        return "客户端内置的 JMeter/JRE 缺可执行位（安装包有问题，请重新安装）：" + "、".join(bad)
    return ""


def bundled_jmeter_dir() -> str:
    """客户端随包内置的只读 JMeter 目录（`<perf_runtime>/jmeter`）；不存在时返回空串。"""
    runtime_dir = _bundled_runtime_dir()
    return os.path.join(runtime_dir, JMETER_DIR) if runtime_dir else ""


def _jmeter_version(jmeter_dir: str) -> str:
    jar = os.path.join(jmeter_dir, "bin", "ApacheJMeter.jar")
    try:
        with zipfile.ZipFile(jar) as archive:
            manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8")
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return ""
    for line in manifest.splitlines():
        key, _, value = line.partition(":")
        if key == "Implementation-Version":
            return value.strip()
    return ""


def report_template_dir(jmeter_dir: str) -> str:
    """同版本优先用内置模板，供工作区里的模板有缺件时使用。"""
    bundled = bundled_jmeter_dir()
    candidates = [jmeter_dir]
    if bundled and (version := _jmeter_version(jmeter_dir)) and version == _jmeter_version(bundled):
        candidates.insert(0, bundled)
    required = (
        "index.html.fmkr",
        "content/css/dashboard.css",
        "content/js/dashboard.js.fmkr",
        "content/pages/OverTime.html.fmkr",
        "content/pages/ResponseTimes.html.fmkr",
        "content/pages/Throughput.html.fmkr",
    )
    for directory in candidates:
        template = os.path.realpath(os.path.join(directory, "bin", "report-template"))
        if all(os.path.isfile(os.path.join(template, name)) for name in required):
            return template
    return ""


def bundled_runtime_manifest() -> dict:
    """读取 `<perf_runtime>/manifest.json`；缺失或无效时返回空字典。"""
    runtime_dir = _bundled_runtime_dir()
    if not runtime_dir:
        return {}
    path = os.path.join(runtime_dir, "manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _bundled_asset_label(manifest: dict) -> str:
    label = (manifest.get("label") or "").strip() if isinstance(manifest, dict) else ""
    if label:
        return label
    mv = str(manifest.get("jmeter_version") or "").strip() if isinstance(manifest, dict) else ""
    jv = str(manifest.get("jre_version") or "").strip() if isinstance(manifest, dict) else ""
    if mv and jv:
        return f"内置 Apache JMeter {mv}（JRE {jv}）"
    if mv:
        return f"内置 Apache JMeter {mv}"
    return "客户端内置 JMeter 5.5（含 JRE 11）"


class PerfWorkspace:
    def __init__(self, root: str):
        self.root = root
        self.workspace_jmeter_dir = os.path.join(root, JMETER_DIR)
        self.scripts_dir = os.path.join(root, SCRIPTS_DIR)
        self.baseline_path = os.path.join(root, BASELINE_NAME)

    def workspace_deployed(self) -> bool:
        """工作区目录里自己部署过 JMeter（带基线文件）。"""
        return os.path.isdir(self.workspace_jmeter_dir) and os.path.exists(self.baseline_path)

    def using_bundled(self) -> bool:
        """当前是否在回落使用客户端内置的只读 JMeter。"""
        return not self.workspace_deployed() and bool(bundled_jmeter_dir())

    @property
    def jmeter_dir(self) -> str:
        """当前生效的 JMeter 目录：工作区自部署优先，否则回落内置只读版。"""
        if self.workspace_deployed():
            return self.workspace_jmeter_dir
        bundled = bundled_jmeter_dir()
        if bundled:
            return bundled
        return self.workspace_jmeter_dir

    # ------------------------------------------------------------------ 状态

    def status(self) -> dict:
        ws_deployed = self.workspace_deployed()
        use_bundled = not ws_deployed and bool(bundled_jmeter_dir())
        deployed = ws_deployed or use_bundled
        base = self.read_baseline() if ws_deployed else None
        if use_bundled:
            asset_name = _bundled_asset_label(bundled_runtime_manifest())
        else:
            asset_name = (base or {}).get("asset_name", "")
        return {
            "root": self.root,
            "exists": os.path.isdir(self.root),
            "deployed": deployed,
            "bundled": use_bundled,
            "bundled_problem": bundled_runtime_problem() if use_bundled else "",
            "workspace_deployed": ws_deployed,
            "source": "workspace" if ws_deployed else ("bundled" if use_bundled else ""),
            "jmeter_dir": self.jmeter_dir,
            "scripts_dir": self.scripts_dir,
            "launcher": self.launcher_path() if deployed else "",
            "asset_name": asset_name,
            "deployed_at": (base or {}).get("deployed_at", 0),
            "n_files": len((base or {}).get("files", {})),
        }

    def launcher_path(self) -> str:
        """JMeter 启动脚本。Windows 用 .bat，其余用无后缀的那个。"""
        return os.path.join(self.jmeter_dir, "bin", _launcher_name())

    def read_baseline(self) -> Optional[dict]:
        try:
            with open(self.baseline_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------------ 部署

    def deploy(self, zip_path: str, asset_name: str = "",
               on_progress=None) -> dict:
        """把 JMeter 压缩包解压进工作区，并记下基线。

        **整个重来而不是增量覆盖**：换版本时旧版本的文件会残留，跟新基线一比全是
        "多出来的"，用户根本分不清哪些是自己装的插件、哪些是上一版的垃圾。
        `scripts/` 不动——那是用户的脚本和结果。
        """
        if not os.path.isfile(zip_path):
            return {"ok": False, "error": f"压缩包不存在：{zip_path}"}

        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.scripts_dir, exist_ok=True)

        if os.path.isdir(self.workspace_jmeter_dir):
            shutil.rmtree(self.workspace_jmeter_dir, ignore_errors=True)
        os.makedirs(self.workspace_jmeter_dir, exist_ok=True)

        try:
            with zipfile.ZipFile(zip_path) as zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
                top = _strip_top_dir(zf.namelist())
                total = len(names)
                for i, name in enumerate(names):
                    rel = name[len(top) + 1:] if top and name.startswith(top + "/") else name
                    if not rel or _unsafe(rel):
                        continue
                    dest = os.path.join(self.workspace_jmeter_dir, rel)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with zf.open(name) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
                    if on_progress and (i % 200 == 0 or i == total - 1):
                        on_progress(i + 1, total)
        except (OSError, zipfile.BadZipFile) as e:
            return {"ok": False, "error": f"解压失败：{e}"}

        self._fix_permissions()
        files = self._scan()
        baseline = {
            "asset_name": asset_name or os.path.basename(zip_path),
            "asset_sha256": sha256_of(zip_path),
            "deployed_at": __import__("time").time(),
            "files": files,
        }
        with open(self.baseline_path, "w", encoding="utf-8") as f:
            json.dump(baseline, f, ensure_ascii=False)

        return {"ok": True, "n_files": len(files), "jmeter_dir": self.workspace_jmeter_dir}

    def _fix_permissions(self) -> None:
        """给启动脚本与自带 JRE 补可执行位。

        Windows 上打的 zip 不带 Unix 权限位，解压到 Mac/Linux 后 `bin/jmeter`
        没有 +x，跑起来是 `Permission denied`——报错跟 JMeter 本身毫无关系，
        很难往权限上想。索性把 bin 下所有无后缀/.sh 的都补上。

        **自带 JRE 那份更隐蔽**（压缩包里带 `jre/`，见 env.bundled_home）：
        `jre/bin/java` 没有 +x 时，"这个文件在不在"照样成立，于是检测认为
        Java 有了，真去执行才抛 PermissionError——而那个异常被 `except OSError`
        吞掉，检测**悄悄回落**到 PATH 上那份，或者报"没找到 Java"。表现是
        "自带 JRE 这条路完全没生效"，一句话都不指向权限。所以 `jre/bin` 与
        `jre/lib` 底下的可执行文件一并补（`jspawnhelper` 在 lib 下，起子进程
        时才用得到，缺了它是运行中途才炸）。
        """
        self._chmod_x_in(os.path.join(self.workspace_jmeter_dir, "bin"), scripts_only=True)
        jre = os.path.join(self.workspace_jmeter_dir, env.BUNDLED_DIR)
        # Temurin 的 Mac 包原样放进来是 jre/Contents/Home（见 env.bundled_home），两处都补
        for home in (jre, os.path.join(jre, "Contents", "Home")):
            if os.path.isdir(home):
                self._chmod_x_in(os.path.join(home, "bin"))
                self._chmod_x_in(os.path.join(home, "lib"))

    @staticmethod
    def _chmod_x_in(dir_path: str, scripts_only: bool = False) -> None:
        """给这个目录下的文件补 +x。

        `scripts_only` 是 JMeter 的 bin 目录那种情形：里面还躺着 .jar、.properties、
        .bat，给它们补可执行位没有意义（也不会出错，只是脏）。JRE 的 bin/lib 下
        则一律补——那里面本来就都是可执行文件，而挑着补就得维护一张名单，
        漏掉一个的表现是"运行到一半才炸"。
        """
        if not os.path.isdir(dir_path):
            return
        for name in os.listdir(dir_path):
            path = os.path.join(dir_path, name)
            if not os.path.isfile(path):
                continue
            if scripts_only and "." in name and not name.endswith(".sh"):
                continue
            try:
                os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP)
            except OSError:
                pass

    def _scan(self) -> Dict[str, str]:
        """扫工作区自己的 jmeter 目录，算出 {相对路径: sha256}（绝不扫只读内置目录）。"""
        out: Dict[str, str] = {}
        for dirpath, _dirs, names in os.walk(self.workspace_jmeter_dir):
            for n in names:
                full = os.path.join(dirpath, n)
                rel = os.path.relpath(full, self.workspace_jmeter_dir).replace(os.sep, "/")
                try:
                    out[rel] = sha256_of(full)
                except OSError:
                    continue
        return out

    # ------------------------------------------------------------------ 体检

    def verify(self) -> dict:
        """跟基线比对。**多出来的文件只提示不算错**——装插件 jar 是正常操作。"""
        if self.using_bundled():
            return {
                "ok": True,
                "clean": True,
                "bundled": True,
                "n_checked": 0,
                "changed": [],
                "missing": [],
                "extra": [],
            }
        base = self.read_baseline()
        if not base:
            return {"ok": False, "error": "还没有部署过，没有基线可比"}
        if not os.path.isdir(self.workspace_jmeter_dir):
            return {"ok": False, "error": "jmeter 目录不见了，需要重新部署"}

        expected: Dict[str, str] = base.get("files", {})
        actual = self._scan()

        changed = sorted(k for k, v in expected.items() if k in actual and actual[k] != v)
        missing = sorted(k for k in expected if k not in actual)
        extra = sorted(k for k in actual if k not in expected)

        return {
            "ok": True,
            "clean": not changed and not missing,
            "changed": changed,
            "missing": missing,
            "extra": extra,
            "n_checked": len(expected),
            "asset_name": base.get("asset_name", ""),
            "deployed_at": base.get("deployed_at", 0),
        }

    def restore(self, zip_path: str) -> dict:
        """把被改过/丢失的文件从压缩包里补回来。

        **只动对不上的那些**，用户自己装的插件（extra）留着不删——他多半是故意放的，
        一起删掉会让人下次不敢再点这个按钮。真要回出厂状态用「重新部署」。
        """
        if self.using_bundled():
            return {"ok": False, "error": "当前使用客户端内置 JMeter，无需恢复"}
        report = self.verify()
        if not report.get("ok"):
            return report
        broken = set(report["changed"]) | set(report["missing"])
        if not broken:
            return {"ok": True, "restored": 0, "message": "本来就是干净的"}
        if not os.path.isfile(zip_path):
            return {"ok": False, "error": f"压缩包不在了，没法恢复：{zip_path}"}

        restored = 0
        try:
            with zipfile.ZipFile(zip_path) as zf:
                top = _strip_top_dir(zf.namelist())
                for name in zf.namelist():
                    if name.endswith("/"):
                        continue
                    rel = name[len(top) + 1:] if top and name.startswith(top + "/") else name
                    if rel not in broken:
                        continue
                    dest = os.path.join(self.workspace_jmeter_dir, rel)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with zf.open(name) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
                    restored += 1
        except (OSError, zipfile.BadZipFile) as e:
            return {"ok": False, "error": f"恢复失败：{e}"}

        self._fix_permissions()
        return {"ok": True, "restored": restored}


def _unsafe(rel: str) -> bool:
    """挡住 zip 里的路径穿越（`../` 或绝对路径）。

    压缩包是我们自己分发的，但校验这一步不能省——一旦某天换成用户上传的包，
    这里就是唯一的防线，而那时没人会想起来补。
    """
    norm = os.path.normpath(rel)
    return norm.startswith("..") or os.path.isabs(norm)
