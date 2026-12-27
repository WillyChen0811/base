"""把 JMeter 的执行命令参数化。

一份 jmx 支持**两种跑法**：

  测试发送(MODE_TEST)  单线程跑一遍，看每条请求的响应对不对。压测前必做——
                       不然 300 并发跑完才发现全是登录失败页。**额外让 jtl 存
                       响应体**（平时不存，几百 MB），且不生成 HTML 报告。
  并发压测(MODE_LOAD)  填并发数与运行时间。按时间跑是常态，按循环次数跑反而少见。

**并发数与运行时间不走 `-J` 属性，跑之前直接写进 jmx**
（`perf/parameterize.apply`）。属性函数那条路是"跑起来才知道对不对"，而且会在
不知不觉间失效——JMeter GUI 保存一次就把 `${__P(...)}` 写没了。写死数字之后，
打开脚本一眼就能核对这次跑的是多少并发、多少秒。命令里因此**没有**
`-Jusers/-Jramp/-Jloops/-Jscheduler/-Jduration`。

## 目标平台只有两种

**Mac 与 Linux 生成出来一字不差**（同一个 `bin/jmeter` shell 脚本、同样的 `/`
路径、同样的 `JVM_ARGS=... jmeter` 写法），所以合成一档 `posix`，不假装有区别。
真正不同的只有 Windows：`bin\\jmeter.bat`、反斜杠路径、`set X=... &&` 的环境变量
写法、双引号。选 Windows 时必须给出工作区在那台机器上的根路径（`D:\\perfws`），
是**整段前缀替换**——Windows 上没有 `/Users` 这个盘。

## 堆内存不进命令行

JMeter 的堆设置在启动脚本里，命令行没有对应参数；而改启动脚本会让工作区的完整性
校验失败（见 workspace.py）。所以起进程时给 `JVM_ARGS` 环境变量。
"""

from __future__ import annotations

import os
import shlex
from typing import Dict, Iterable, List, Optional

from .layout import ScriptLayout, today_stamp

POSIX = "posix"
WINDOWS = "windows"

MODE_TEST = "test"
MODE_LOAD = "load"

# 测试发送时才加的属性：让 jtl 存下请求与响应的完整内容。
# **平时绝不能开**——压测几十万采样，每条都存响应体，jtl 能到几个 GB。
_TEST_SAVE_PROPS = [
    "-Jjmeter.save.saveservice.output_format=xml",
    "-Jjmeter.save.saveservice.response_data=true",
    "-Jjmeter.save.saveservice.samplerData=true",
    "-Jjmeter.save.saveservice.requestHeaders=true",
    "-Jjmeter.save.saveservice.responseHeaders=true",
]

# 两条**都是为了"跑起来之后界面上有动静"**，与跑出来的数无关：
#
# - `summariser.interval` —— 非 GUI 模式下控制台的进度就只有 Summariser 那几行，
#   **默认 30 秒一次，而且只在有采样到来、跨过时间边界时才打印**。接口慢、并发低
#   的时候几十秒不出一个字，看着像卡死了。调到 6 秒。
# - `saveservice.autoflush` —— 每条采样立刻落进 jtl，不攒着。界面据此显示
#   "已跑 N 个采样、失败 M 个"，**不再等 JMeter 打印**——试跑那种跑几秒就完的，
#   Summariser 可能从头到尾一行都不打。
#
# 代价：autoflush 每条采样多一次 flush。JMeter 自己的文档就把它列为"要实时看
# 结果时打开"的选项，几百并发下实测没有可见影响；换来的是整个运行过程可见。
_PROGRESS_PROPS = [
    "-Jsummariser.out=true",
    "-Jsummariser.interval=6",
    "-Jjmeter.save.saveservice.autoflush=true",
]


def _q_posix(text: str) -> str:
    """POSIX 引号。路径里有空格是常态（`~/性能 测试/`），不引起来 JMeter 只会收到
    半截路径，然后报一个跟路径毫无关系的错。"""
    return shlex.quote(str(text))


def _q_win(text: str) -> str:
    """Windows 引号。cmd 里只有双引号，且不需要转义反斜杠。"""
    s = str(text)
    return f'"{s}"' if (" " in s or not s) else s


class RunPlan:
    """一次运行的全部信息：名字、路径、命令、环境变量。"""

    def __init__(self, workspace, script_name: str, vu: int = 1,
                 date: str = "", seq: Optional[int] = None,
                 heap_mb: int = 0, mode: str = MODE_LOAD,
                 duration_s: int = 0, ramp: int = 0, java_home: str = "", taken: Iterable[str] = ()):
        self.workspace = workspace
        self.layout = ScriptLayout(workspace.scripts_dir, script_name)
        self.mode = MODE_TEST if mode == MODE_TEST else MODE_LOAD
        self.date = date or today_stamp()
        # 测试发送恒定单线程：它要验的是"脚本对不对"，并发是另一回事
        self.vu = 1 if self.mode == MODE_TEST else max(1, int(vu or 1))
        self.duration_s = 0 if self.mode == MODE_TEST else max(0, int(duration_s or 0))
        self.ramp = max(0, int(ramp or 0))
        # 测试发送的产物跟压测分开（名字带 `_试跑`），免得混进"这个脚本跑过
        # 哪些"的历史里。**序号也各数各的**：混着数的话试跑每次都算出 01，
        # 第二次就撞上第一次那份 jtl，而 JMeter 遇到已存在的 jtl 是往后追加，
        # 两次结果混进一个文件——报告照着 jtl 生成，等发现数字不对已经晚了
        self.seq = seq if seq else self.layout.next_seq(
            self.date, self.vu, test=self.is_test, taken=taken)
        self.run_name = self.layout.run_name(
            self.date, self.vu, self.seq, test=self.is_test)
        self.paths = self.layout.run_paths(self.run_name)
        self.launcher = workspace.launcher_path()
        self.heap_mb = int(heap_mb or 0)
        # 这次用哪份 Java。**只在复制给人的那条命令里用得上**（起进程是主进程
        # 的活，它自己会把 JAVA_HOME 与 PATH 摆好，见 runner.js 的 withJava）
        self.java_home = str(java_home or "")

    @property
    def is_test(self) -> bool:
        return self.mode == MODE_TEST

    # ------------------------------------------------------- 本机执行用

    def props(self) -> List[str]:
        """`-J` 属性。**并发与运行时间不在这里**——它们跑之前已经写进 jmx 了
        （`parameterize.apply`）。这儿只剩两类跟"这次怎么记录"有关的：
        进度（让 Summariser 勤快点、每条采样立刻落盘）与试跑时存响应正文。
        """
        if self.is_test:
            return [*_TEST_SAVE_PROPS, *_PROGRESS_PROPS]
        return [*_PROGRESS_PROPS]

    def argv(self) -> List[str]:
        """起进程用的参数数组。不经 shell，所以不加引号——加了会变成路径的一部分。"""
        args = [
            self.launcher, "-n",
            "-t", self.paths["jmx"],
            "-l", self.paths["jtl"],
        ]
        # 测试发送不出 HTML 报告：跑一遍的报告没有意义，还多花几秒
        if not self.is_test:
            args += ["-e", "-o", self.paths["report"]]
        args += ["-j", self.paths["log"], *self.props()]
        return args

    @property
    def java_is_bundled(self) -> bool:
        """这次用的是不是 JMeter 包里自带的那份 JRE（在工作区或内置 JMeter 目录下）。

        判据是"它在不在工作区或当前生效的 jmeter_dir 里"，不看 `env.detect` 给的
        source——命令是复制到别的机器上跑的，那边的 PATH、JAVA_HOME 什么样我们不
        知道。**工作区里那份跟着脚本目录一起过去，客户端内置那份也随本机 JMeter
        一起存在，路径都能算得出来；机器上装的那份不能**，所以只有前者才往命令里写。
        """
        if not self.java_home:
            return False
        home = os.path.normpath(self.java_home)
        for base in (self.workspace.root, self.workspace.jmeter_dir):
            if not base:
                continue
            norm = os.path.normpath(base)
            if home == norm or home.startswith(norm + os.sep):
                return True
        return False

    def env(self) -> Dict[str, str]:
        """额外的环境变量。堆内存在这里，不去改 JMeter 的启动脚本。"""
        if self.heap_mb <= 0:
            return {}
        # -Xms 与 -Xmx 给同一个值：压测过程中堆扩容会引入一次 full GC，
        # 那一下会体现在响应时间上，而它跟被测系统毫无关系。
        return {"JVM_ARGS": f"-Xms{self.heap_mb}m -Xmx{self.heap_mb}m"}

    # ------------------------------------------------------- 复制给人用

    def _remap(self, path: str, target: str, remote_root: str) -> str:
        """把本机路径换成目标机器上的路径。

        只在目标是 Windows 时才需要：**整段前缀替换**，不是把斜杠翻个面——
        Windows 上没有 `/Users` 这个盘，翻面之后是个不存在的路径，
        而 JMeter 报的错只会是"文件找不到"，看不出是路径映射错了。
        """
        if target != WINDOWS:
            return path
        root = os.path.normpath(self.workspace.root)
        p = os.path.normpath(path)
        # 远端工作区沿用自部署目录结构，客户端资源路径只适用于本机。
        if remote_root and self.workspace.using_bundled():
            bundled = os.path.normpath(self.workspace.jmeter_dir)
            if p == bundled or p.startswith(bundled + os.sep):
                p = os.path.join(self.workspace.workspace_jmeter_dir, os.path.relpath(p, bundled))
        if remote_root and (p == root or p.startswith(root + os.sep)):
            rel = os.path.relpath(p, root)
            p = os.path.join(remote_root.rstrip("\\/"), rel)
        return p.replace("/", "\\")

    def command_text(self, target: str = POSIX, remote_root: str = "") -> str:
        """给用户复制到终端的那一行。"""
        win = target == WINDOWS
        q = _q_win if win else _q_posix

        launcher = self.launcher
        if win:
            # 启动脚本换成 .bat：POSIX 那个无后缀的 shell 脚本在 Windows 上跑不了
            launcher = os.path.join(os.path.dirname(launcher), "jmeter.bat")

        parts = [
            self._remap(launcher, target, remote_root), "-n",
            "-t", self._remap(self.paths["jmx"], target, remote_root),
            "-l", self._remap(self.paths["jtl"], target, remote_root),
        ]
        if not self.is_test:
            parts += ["-e", "-o", self._remap(self.paths["report"], target, remote_root)]
        parts += ["-j", self._remap(self.paths["log"], target, remote_root), *self.props()]

        line = " ".join(q(p) for p in parts)

        env = dict(self.env())
        # **自带 JRE 时必须把它写进命令里**：这台机器上多半压根没有系统 Java
        # （包自带 JRE 的全部理由就是这个），复制出去的命令不带就是一句
        # `Not able to find Java executable or version`，而界面上点「开始压测」
        # 明明跑得通——那是主进程自己摆好了环境，命令文本没沾上。
        # **机器上装的那份不写**：命令是复制到别处跑的，那边照着自己的 PATH
        # 找就行，写一个本机路径过去反而是错的。
        java_home = ""
        if self.java_is_bundled:
            java_home = self._remap(self.java_home, target, remote_root)
        if not env and not java_home:
            return line

        if win:
            # cmd 里没有"给单条命令设环境变量"的写法，只能 set 完再 &&。
            # **Windows 上认的是 PATH 不是 JAVA_HOME**：jmeter.bat 从头到尾没读过
            # JAVA_HOME。版本检查跑裸 java，通过 PATH 定位；启动走 JM_LAUNCH。
            # `set "K=V"` 而不是 `set K=V`：路径里有空格时后者会把空格连同后面的
            # ` && ` 一起吃进变量值（cmd 的 set 取整行），而 `D:\Program Files\…`
            # 是常态。引号是 cmd 的写法，不会进到值里
            head = []
            if java_home:
                head.append(f'set "JAVA_HOME={java_home}"')
                head.append(f'set "JM_LAUNCH={java_home}\\bin\\java.exe"')
                head.append(f'set "PATH={java_home}\\bin;%PATH%"')
            head += [f'set "{k}={v}"' for k, v in env.items()]
            return " && ".join(head) + " && " + line
        # POSIX 的 bin/jmeter 最后一行是 `"$JAVA_HOME/bin/java" … -jar`，认 JAVA_HOME
        head = ""
        if java_home:
            head += f"JAVA_HOME={_q_posix(java_home)} "
        head += "".join(f"{k}={_q_posix(v)} " for k, v in env.items())
        return head + line

    # ------------------------------------------------------------------ 检查

    def problems(self) -> List[str]:
        """动手前能看出来的毛病。

        **JMeter 对这些的报错很难懂**：jmx 不存在会抛一串 Java 栈；结果文件已存在
        它会往后追加，两次压测的数据混进一个 jtl，而报告是照着 jtl 生成的——
        等发现数字不对，已经是分析阶段了。
        """
        out = []
        # 工作区在系统临时目录里：**先拦住，不让跑**。跑得越久攒的结果越多，
        # 而系统清一次全没——包括这次的 jtl 与报告。理由见 workspace.temp_dir_reason
        from .workspace import temp_dir_reason
        reason = temp_dir_reason(self.workspace.root)
        if reason:
            out.append(reason)
        if not os.path.isfile(self.launcher):
            out.append("JMeter 还没部署到性能工作区")
        if not os.path.isfile(self.paths["jmx"]):
            out.append(f"脚本不存在：{self.paths['jmx']}")
        if os.path.exists(self.paths["jtl"]):
            out.append(f"结果文件已存在，再跑会追加进同一个文件：{self.paths['jtl']}")
        if not self.is_test and os.path.isdir(self.paths["report"]) \
                and os.listdir(self.paths["report"]):
            out.append("报告目录已有内容，JMeter 会拒绝覆盖")

        # 这里曾经有一条"这个脚本的并发/时间写死在文件里、-J 不生效"的警告，
        # 配一个「修好这个脚本」的按钮。**整套已下线**：并发与时间现在就是
        # 写死在文件里的（跑之前由 parameterize.apply 写进去），那正是要的。
        return out

    def to_dict(self, target: str = POSIX, remote_root: str = "") -> dict:
        return {
            "run_name": self.run_name,
            "mode": self.mode,
            "date": self.date,
            "vu": self.vu,
            "duration_s": self.duration_s,
            "seq": self.seq,
            "script": self.layout.name,
            "paths": self.paths,
            "argv": self.argv(),
            "env": self.env(),
            "command": self.command_text(target, remote_root),
            "target": target,
            "problems": self.problems(),
        }
