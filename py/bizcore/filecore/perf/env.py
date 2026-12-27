"""Java 环境检测。

**这个模块只查不装。** 装 JDK 是用户自己的事：客户端从服务器取安装包，用户双击
装完再回来点重新检测。理由很实在——JDK 是一次性安装，为它给每台机器的安装包背
200MB 不值当，而且装到系统里的 JDK 别的工具也能用。

**但现场那台机器常常两条都走不通**：连不上后端就取不到安装包，客户单位也未必
允许往机器上装软件。所以另留了一条路——JMeter 的压缩包里可以自带一份 JRE，
部署时跟着解压到 `<jmeter>/jre/`，`bundled_home()` 认这个固定位置。这条路上
什么都不用装，代价是压缩包大三十来兆。

JMeter 5.5 要 Java 8+；我们分发的 JDK 安装包是 21，自带的 JRE 是 11——挑 11 是
因为 5.5 那个年代按 8/11 测，17 以上它会刷一片 illegal reflective access 警告，
一部分第三方插件在上面直接挂。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from typing import Optional

MIN_MAJOR = 8

# 自带 JRE 在 JMeter 目录里的位置。跟着压缩包一起解压进来，所以是相对 jmeter_dir 的
BUNDLED_DIR = "jre"

# 检测失败时用来说清楚"是哪一份用不了"。**必须说是哪一份**：同一句"跑不起来"，
# 落在自带 JRE 上要去查解压（权限、架构），落在环境变量上是机器上那份的事，
# 两个方向完全不同
_WHERE = {
    "specified": "指定的那份 Java",
    "bundled": "JMeter 包里自带的 JRE",
    "env": "环境变量 JAVA_HOME 指的那份 Java",
    "path": "PATH 上的 java",
}

# `openjdk version "21.0.2" 2024-01-16 LTS` / `java version "1.8.0_261"`
_VER = re.compile(r'version\s+"(\d+)(?:\.(\d+))?[^"]*"')


def _no_window() -> dict:
    """Windows 上别让子进程闪出一个控制台黑框。

    客户端是无控制台的窗口程序，起 `java -version` 这种子进程时系统会**替它开一个
    新控制台**——用户看到的是屏幕上闪过一个黑框，而这一步只是在探测环境，
    看着像程序出了什么事。其它平台没有这个标志，给空字典。
    """
    flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flag} if flag else {}


def _major(version_text: str) -> int:
    """从版本串里取大版本号。

    Java 8 及以前写作 `1.8.0_261`（大版本在第二段），9 起写作 `21.0.2`（第一段）。
    只看第一段的话，Java 8 会被读成 1，然后判定"版本太低"——而它其实是够用的。
    """
    m = _VER.search(version_text)
    if not m:
        return 0
    first, second = int(m.group(1)), int(m.group(2) or 0)
    return second if first == 1 else first


def bundled_home(jmeter_dir: str) -> str:
    """JMeter 目录里自带的那份 JRE；没带就返回空串。

    现场机装不了 JDK 是常态——那台机器不联网（JDK 安装包要从后端取，取不到），
    或者客户单位根本不让往机器上装软件。所以我们分发的 JMeter 包里可以直接带
    一份 JRE，部署时跟着解压进 `<jmeter>/jre/`。

    **位置写死成 `jre`，不做成可配置的。** 这个包是我们自己打的，位置由我们
    说了算；让用户去配一遍只是多一处能配错的地方，而配错的表现是"检测不到
    Java"——跟没带 JRE 一模一样，查不出区别。

    **Mac 上还认 `jre/Contents/Home`**：Temurin 的 macOS 包解开是个 bundle
    （`jdk-11…-jre/Contents/Home/bin/java`），用户自己往 JMeter 包里塞 JRE 时
    常常整个目录原样放进 `jre/`。客户端内置的那份打包时已经摊平成 `jre/bin/java`
    （见 macClient/scripts/prepare-perf-runtime.js），两种都认，先认摊平的。
    """
    if not jmeter_dir:
        return ""
    root = os.path.join(jmeter_dir, BUNDLED_DIR)
    exe_name = "java.exe" if os.name == "nt" else "java"
    for home in (root, os.path.join(root, "Contents", "Home")):
        if os.path.isfile(os.path.join(home, "bin", exe_name)):
            return home
    return ""


def detect(java_home: str = "", jmeter_dir: str = "") -> dict:
    """查有没有可用的 Java。

    优先用调用方指定的 JAVA_HOME，其次 JMeter 包里自带的 JRE，再次环境变量，
    最后 PATH 上的 java。
    **返回里带 `java_exe` 与 `java_home`**：JMeter 的启动脚本认 JAVA_HOME，
    起进程时要把它传下去，否则用户装了 JDK 但没配环境变量照样跑不起来——
    而 JMeter 的报错是 `Not able to find Java executable`，看不出是我们没传。

    **自带的那份排在环境变量前面**，是因为它跟这个 JMeter 版本是配好一起测过的，
    而机器上 JAVA_HOME 指的那份什么都可能是——版本太低、装了一半、指向已经
    删掉的目录。真要用机器上那份，走 `java_home` 参数显式指定，那是用户的决定，
    排第一。

    返回里的 `source` 说明这份 Java 是从哪儿来的（`specified` / `bundled` /
    `env` / `path`），只用于界面上告诉用户一声，不参与判断。
    """
    candidates = []
    if java_home:
        candidates.append((java_home, "specified"))
    bundled = bundled_home(jmeter_dir)
    if bundled:
        candidates.append((bundled, "bundled"))
    if os.environ.get("JAVA_HOME"):
        candidates.append((os.environ["JAVA_HOME"], "env"))

    # **第一个失败的候选要留着**：全都不成时报它，而不是笼统一句"没找到 Java"。
    # 这条在自带 JRE 之后尤其要紧——`jre/bin/java` 在、但没有可执行位（Windows
    # 上打的包解压到 Mac 就这样）、或者版本太低、或者架构不对，都会走到这儿。
    # 报"没找到 Java，去装 JDK"是**误诊**：用户真去装了一个 JDK，问题被盖过去，
    # 而包里那份 JRE 从此一直是坏的，谁也不知道
    first_fail = None

    def _keep(info: dict, home: str, source: str) -> None:
        """记下第一个失败的候选，**但 java_home 一律留空**。

        这个字典是要返回给调用方的，而 `java_home` 会被一路传下去当成"用这份
        Java 跑"：runner 拿它设 JAVA_HOME **并把它的 bin 顶到 PATH 最前面**。
        失败的那份填进去，等于把一份已知坏掉的 JRE 塞到 PATH 前面——机器上本来
        有一份好的系统 Java 也会跟着跑不起来，**比不报还糟**。
        （与本模块开头那条同一个理由：推不出来就留空，设一个错的反而把通的路堵死。）
        路径不写进字段，写进 message 里给人看。
        """
        nonlocal first_fail
        if first_fail is None:
            info["java_home"] = ""
            info["source"] = source
            info["message"] = (f"{_WHERE.get(source, source)}（{home}）用不了："
                               f"{info['message']}")
            first_fail = info

    for home, source in candidates:
        exe = os.path.join(home, "bin", "java.exe" if os.name == "nt" else "java")
        if os.path.isfile(exe):
            info = _probe(exe)
            if info["ok"]:
                info["java_home"] = home
                info["source"] = source
                return info
            _keep(info, home, source)

    exe = shutil.which("java")
    if exe:
        info = _probe(exe)
        if info["ok"]:
            info["java_home"] = _home_for(exe)
            info["source"] = "path"
            return info
        _keep(info, _home_for(exe), "path")

    if first_fail:
        return first_fail
    return {
        "ok": False,
        "source": "",
        "java_exe": "",
        "java_home": "",
        "version": "",
        "major": 0,
        "message": "这台机器上没有找到 Java，需要先安装 JDK",
    }


def _looks_like_home(path: str) -> bool:
    """像不像一个真 JAVA_HOME：得同时有 bin/java 和 lib。"""
    if not path or not os.path.isdir(path):
        return False
    exe = os.path.join(path, "bin", "java.exe" if os.name == "nt" else "java")
    return os.path.isfile(exe) and os.path.isdir(os.path.join(path, "lib"))


def _home_for(exe: str) -> str:
    """给一个 java 可执行文件，找出它对应的 JAVA_HOME。宁可返回空也不返回错的。

    **Mac 上不能从 `/usr/bin/java` 反推**：那是系统的转发壳，realpath 之后还是它
    自己，反推得到 `/usr`——`/usr/bin/java` 能跑，但 `/usr` 不是 JAVA_HOME，
    JMeter 的启动脚本按它去找 `$JAVA_HOME/lib` 就会出错。Mac 上要问
    `/usr/libexec/java_home`，那才是真路径。

    推不出来就**返回空串，调用方据此不设这个环境变量**——不设的话 JMeter 会自己
    走 PATH 上的 java，本来就是通的；设一个错的反而把通的路堵死。
    """
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(["/usr/libexec/java_home"],
                                  capture_output=True, timeout=10, **_no_window())
            home = (proc.stdout or b"").decode("utf-8", "replace").strip()
            if _looks_like_home(home):
                return home
        except (OSError, subprocess.SubprocessError):
            pass

    guess = os.path.dirname(os.path.dirname(os.path.realpath(exe)))
    return guess if _looks_like_home(guess) else ""


def _probe(exe: str) -> dict:
    try:
        # java -version 走的是 stderr，不是 stdout
        proc = subprocess.run([exe, "-version"], capture_output=True, timeout=15,
                              **_no_window())
        text = (proc.stderr or b"").decode("utf-8", "replace") \
            or (proc.stdout or b"").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "java_exe": exe, "java_home": "", "version": "",
                "major": 0, "message": f"执行 java -version 失败：{e}"}

    major = _major(text)
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    if proc.returncode != 0:
        return {"ok": False, "java_exe": exe, "java_home": "", "version": first_line,
                "major": major, "message": f"java -version 退出码为 {proc.returncode}（{first_line or '无输出'}）"}
    if major < MIN_MAJOR:
        return {"ok": False, "java_exe": exe, "java_home": "", "version": first_line,
                "major": major,
                "message": f"Java 版本太低（{first_line or '未知'}），JMeter 需要 {MIN_MAJOR} 以上"}
    return {"ok": True, "java_exe": exe, "java_home": "", "version": first_line,
            "major": major, "message": ""}
