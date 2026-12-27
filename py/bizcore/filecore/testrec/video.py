"""录像的重封装与合并 —— 两件事都只是 ffmpeg 的 `-c copy`，**不重新编码**。

## 为什么在 filecore 而不在 shared

录像只存在于**跑客户端的那台机器**的产物目录里：backend 从来看不到这些文件，
也没有理由去合并它们（它那边是文档组装）。所以放 filecore，与
`filecore/perf/`（压测产物）、`filecore/traffic/`（录制产物）同一层。
**但 ffmpeg 的查找不另写一份**——`shared/seal/extractor` 里早就有一套
（封盘那边分离音视频要用），连"GUI 应用拿不到终端 PATH"那个坑都已经解决了，
直接调它的 `get_ffmpeg_path()` / `get_ffprobe_path()`。

## 两件事各自要什么

- **重封装**（录完每一段顺手跑一次）：`MediaRecorder` 边录边写、录完不回头补
  文件头，所以录出来的 webm **既没有时长也没有 cues 索引**。过一遍 `-c copy`
  就都有了。实测那份 28MB 的真实录像：ffprobe 读时长从 `N/A` 变成 734.424 秒，
  cues（Matroska 元素 `0x1C53BB6B`）从无到有，**耗时 0.5 秒**。
- **合并**（导出给客户时）：几段接成一个普通 webm，客户用什么播放器都放得开。
  实测两段拼一份 **0.048 秒**，时长正好是两段之和。合并成单个文件之后，
  原来"多段+打点"的导航就没了，所以顺带能把"段"与"打点"写成 ffmpeg 的
  章节元数据（`merge_clips` 的 `chapters`/`marks` 参数），VLC/PotPlayer/
  IINA 都认，`-c copy` 之后再补一次 `-map_metadata` 同样不重新编码。

## 调用侧的三条（都踩过或差点踩）

- **一律 `shell=False` + 参数列表**，绝不拼命令行字符串。用户的录像路径就长这样：
  `~/Documents/FileCore测试记录/测试记录/未挂靠/260909_02/record.webm`——中文
  加空格，过 shell 就要操心引号，而引号错了的表现是"找不到文件"。
- **超时要有，而且超时后要真把进程杀掉**：合并一份大录像可能几十秒，卡住不
  返回的话上层是等着它的，界面一直转圈。
- **失败要带上 stderr**：`-v error` 之后 stderr 里就是那一句真正的原因
  （"No such file"、"Invalid data found"），只报一个退出码没法查。
"""

import os
import shutil
import subprocess
import sys
import tempfile
from typing import Callable, List, Optional

from bizcore.shared.seal.extractor import get_ffmpeg_path, get_ffprobe_path

# 一段录像最长能跑多久。合并按每段的量级放宽——一小时的录像 `-c copy` 也就
# 几秒，给到十分钟是**为磁盘慢或文件在网络盘上留的余量**，不是正常耗时。
REMUX_TIMEOUT = 10 * 60
MERGE_TIMEOUT = 30 * 60


def ffmpeg_status(what: str = "") -> dict:
    """这台机器有没有 ffmpeg，以及**没有的话会怎样**。

    `what` 是调用方在说"少了它这件事就做不成"。光一句"没找到 ffmpeg"用户没法
    判断该干什么，而"导出会退回多段播放器"与"这段录像不重封装"下一步动作完全
    不同（与 `transcribe.check()` 那句"缺的是哪一样"同一条）。
    """
    ffmpeg = ffprobe = ""
    try:
        ffmpeg = get_ffmpeg_path()
    except FileNotFoundError:
        pass
    try:
        ffprobe = get_ffprobe_path()
    except FileNotFoundError:
        pass
    if ffmpeg and ffprobe:
        return {"ok": True, "ffmpeg": ffmpeg, "ffprobe": ffprobe, "note": ""}
    missing = " 和 ".join([n for n, p in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not p])
    how = ("装一个就行：终端里跑 brew install ffmpeg。" if sys.platform == "darwin"
           else "装一个 ffmpeg（把它所在的目录加进 PATH）就行。")
    tail = f"，{what}" if what else ""
    return {"ok": False, "ffmpeg": ffmpeg, "ffprobe": ffprobe,
            "note": f"这台机器上没找到 {missing}{tail}。{how}"}


def _run(args: List[str], timeout: int) -> dict:
    """跑一次 ffmpeg，收 stderr。返回 `{ok, message}`。"""
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        # `subprocess.run` 超时会自己 kill 掉子进程再抛，这里不必再收拾
        return {"ok": False, "message": f"ffmpeg 跑了 {timeout // 60} 分钟还没完，已中止。"}
    except FileNotFoundError:
        return {"ok": False, "message": "没找到 ffmpeg"}
    except OSError as e:
        return {"ok": False, "message": f"起不来 ffmpeg：{e}"}
    if p.returncode == 0:
        return {"ok": True, "message": ""}
    err = (p.stderr or b"").decode("utf-8", "replace").strip()
    # 真出错时 stderr 可能刷很长，取最后一行——那一行才是原因
    last = err.splitlines()[-1] if err else ""
    return {"ok": False, "message": last or f"ffmpeg 退出码 {p.returncode}"}


def probe_duration_ms(path: str) -> Optional[int]:
    """读媒体时长（毫秒）。读不出来返回 None。"""
    try:
        ffprobe = get_ffprobe_path()
    except FileNotFoundError:
        return None
    try:
        p = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, timeout=120, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if p.returncode != 0:
        return None
    try:
        seconds = float((p.stdout or b"").decode("utf-8", "replace").strip())
    except ValueError:
        return None
    return int(round(seconds * 1000)) if seconds > 0 else None


def remux_clip(path: str) -> dict:
    """就地重封装一段录像，让它自带时长与 cues。

    **录像丢了是补不回来的**（那一场测试已经做完了），所以动作分得很死：

      1. 写**临时文件**，原件全程不动；
      2. 校验产物——在、非空、**ffprobe 读得出时长**。少了第三条，一个 ffmpeg
         返回 0 却只写了半截的文件也会被当成成功换上去；
      3. 校验过了才 `os.replace` 换上（同目录，同一个文件系统上是原子的）。

    任何一步不成 **原件原样留着**，只回一句话让上层报到界面。所以
    `ok=False` 一律意味着"原件完好，只是没优化成"。

    **不动库里的 `duration_ms`**：那一栏存的是**墙钟**（见
    `macClient/src/main/testrec/video.js` 文件头的实测说明），而打点、步骤、段的
    `at_ms` 全都挂在这条墙钟轴上。媒体时长比墙钟短 0.15~0.3 秒（实测同一场：
    墙钟 734.710s 对媒体 734.424s、12.409s 对 12.252s），拿它去订正 `duration_ms`
    就等于把整条时间轴挪一下，而打点是按老轴记的——**图省事订正一栏，代价是
    全场打点错位**。所以这里只把真实媒体时长**回报**给调用方，改不改由它定
    （导出合并那一步要用它换算，见 merge_clips）。
    """
    env = ffmpeg_status("这段录像就不重封装了（不影响回放，只是跳转会慢一点）")
    if not env["ok"]:
        return {"ok": False, "changed": False, "message": env["note"]}
    if not os.path.isfile(path):
        return {"ok": False, "changed": False, "message": f"文件不在了：{path}"}

    folder = os.path.dirname(path) or "."
    stem, ext = os.path.splitext(os.path.basename(path))
    ext = ext or ".webm"
    # 临时文件放**同一个目录**：换上去那一步要靠 os.replace 的原子性，而它
    # **跨文件系统会直接抛 OSError**。系统临时目录与用户的产物目录很可能不在
    # 同一个卷上（产物目录常被指到外接盘）。
    tmp = os.path.join(folder, f".{stem}-remux-{os.getpid()}{ext}")

    def drop_tmp():
        try:
            os.remove(tmp)
        except OSError:
            pass   # 删不掉也不影响原件

    # 上一次跑到一半程序就没了（崩溃、强杀、关机）留下的半截临时文件：
    # 名字带的是**那一次的进程号**，本次的 drop_tmp 认不出它们，不收拾就一次
    # 攒一个，堆在用户的产物目录里（是隐藏文件，更不会有人发现）。
    prefix = f".{stem}-remux-"
    try:
        for name in os.listdir(folder):
            if name.startswith(prefix) and name.endswith(ext):
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass   # 正被别的进程写着就留着，下次再说
    except OSError:
        pass   # 目录列不出来（权限）不影响下面，真不行 ffmpeg 那步自然会报

    drop_tmp()
    r = _run([env["ffmpeg"], "-v", "error", "-y", "-i", path, "-c", "copy", tmp], REMUX_TIMEOUT)
    if not r["ok"]:
        drop_tmp()
        return {"ok": False, "changed": False, "message": f"重封装没成：{r['message']}"}
    if not os.path.isfile(tmp) or os.path.getsize(tmp) <= 0:
        drop_tmp()
        return {"ok": False, "changed": False, "message": "重封装没成：产物是空的。"}
    # **校验的判据是"读得出时长"**，不是"文件在"：重封装的全部意义就在这个时长
    # 上，读不出来说明这一趟白跑了，那就别拿它去换原件。
    duration = probe_duration_ms(tmp)
    if not duration:
        drop_tmp()
        return {"ok": False, "changed": False, "message": "重封装没成：产物读不出时长。"}
    try:
        os.replace(tmp, path)
    except OSError as e:
        drop_tmp()
        return {"ok": False, "changed": False, "message": f"重封装没成（换不上去）：{e}"}
    return {"ok": True, "changed": True, "message": "", "duration_ms": duration}


def _wall_to_media_ms(wall_ms: int, clips: List[dict], media_ms: List[int]) -> Optional[int]:
    """把墙钟轴（`at_ms`/`start_ms` 挂的那根轴）上的一个时间点，换算到合并后
    文件的媒体轴上。

    `clips`/`media_ms` 一一对应（下标相同）：`clips[i]` 是传给 `merge_clips`
    的第 i 段（带它在墙钟轴上的 `offset_ms`/`duration_ms`），`media_ms[i]` 是
    **量出来的**那一段真实媒体时长——与 `merge_clips` 主体是同一份数据，这里
    不重新量一次、也不重新猜顺序（这正是任务要求"章节时间必须走同一套换算"）。

    命中某一段（`wall_ms` 落在它的 `[offset_ms, offset_ms+duration_ms)` 里）
    就把段内偏移换算到媒体轴上——超出这一段真实时长的部分裁到段尾（媒体比墙钟
    短 0.15~0.3 秒，见 `remux_clip` 的实测，理论上不会真的越界，裁一下只是保险）；
    越过最后一段（比如某个段/打点的时间正好等于整场终点）钉在整份媒体的结尾。

    **落在两段之间的空档就返回 `None`**：那是墙钟轴上"这一段本该有、但调用方
    没把它传进 `clips` 里"的地方（文件缺了，导出前被过滤掉了）。宁可让调用方
    跳过这个点，不猜一个位置出来——猜错的章节比不写危险得多。
    """
    acc = 0
    n = len(clips)
    for i in range(n):
        off = int(clips[i].get("offset_ms") or 0)
        wall_dur = int(clips[i].get("duration_ms") or 0)
        dur = int(media_ms[i]) if i < len(media_ms) else 0
        if wall_ms < off:
            return None   # 上一段结束到这一段开始之间的空档
        if wall_ms < off + wall_dur or i == n - 1:
            within = max(0, wall_ms - off)
            return acc + min(within, dur)
        acc += dur
    return None


def _ffmetadata_text(entries: List[dict]) -> str:
    """拼一份标准 `;FFMETADATA1` 文本。`entries` 每项 `{start, end, title}`
    （单位毫秒，`TIMEBASE=1/1000`）。"""
    lines = [";FFMETADATA1"]
    for e in entries:
        title = str(e.get("title") or "").replace("\r", " ").replace("\n", " ")
        lines.append("[CHAPTER]")
        lines.append("TIMEBASE=1/1000")
        lines.append(f"START={int(e['start'])}")
        lines.append(f"END={int(e['end'])}")
        lines.append(f"title={title}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _chapter_entries(clips: List[dict], media_ms: List[int],
                      chapters: Optional[List[dict]],
                      marks: Optional[List[dict]]) -> tuple:
    """把"段"与"打点"一起换算、排好序，配成 ffmpeg 认的章节条目。

    **段与打点要能一眼区分**（任务原话），分别加前缀 `【段】`/`【点】`——中文
    方括号在 PotPlayer/IINA 的章节菜单里都实测显示正常（见任务背景），比符号
    更不容易被误认成乱码。

    **段名带挂的需求**：与内置回放窗口的 `chapterList()`（`Record.vue`）同一
    口径——那边已经这么做了，发给客户的播放器上没有别的地方摆"这段测的是哪条
    需求"，两处不一致只会让人怀疑哪个才对。

    **段名/打点说明留空时给一个兜底名**（现场没工夫打字是常态，见
    `TestRecChapter`/`TestRecMark` 的文档字符串）：段用"第N段"（N 是它的
    `seq`，与 `player-core.js` 的兜底同一条），打点用"标记N"（N 是它在这一场
    里的第几个打点，1 起）。

    **段是区间、打点是近零时长的点**（任务原话，两者刻意不合成一套"边界点"
    ——那样会让打点把段名"截断"到打点那一刻，反而丢了段本来的范围）。

    返回 `(entries, notes)`：`entries` 按 START 排好序，`notes` 是"因为对应的
    录像段缺失，没写进去"这一类要回到界面的话（宁可不写，不猜一个位置）。
    """
    entries: List[dict] = []
    notes: List[str] = []

    dropped_chapters = 0
    for c in chapters or []:
        start = _wall_to_media_ms(int(c.get("start_ms") or 0), clips, media_ms)
        end_wall = c.get("end_ms")
        end = _wall_to_media_ms(int(end_wall) if end_wall is not None else
                                 int(c.get("start_ms") or 0), clips, media_ms)
        if start is None or end is None:
            dropped_chapters += 1
            continue
        if end <= start:
            end = start + 1
        seqs = list(c.get("requirement_seqs") or [])
        tail = f"（需求 {'、'.join(str(s) for s in seqs)}）" if seqs else ""
        name = str(c.get("title") or "").strip() or f"第{c.get('seq') or '?'}段"
        entries.append({"start": start, "end": end, "title": f"【段】{name}{tail}",
                        "_kind": 0})
    if dropped_chapters:
        notes.append(f"有 {dropped_chapters} 个段对应的录像缺失，没写进章节里。")

    dropped_marks = 0
    for idx, m in enumerate(marks or [], start=1):
        at = _wall_to_media_ms(int(m.get("at_ms") or 0), clips, media_ms)
        if at is None:
            dropped_marks += 1
            continue
        label = str(m.get("label") or "").strip() or f"标记{idx}"
        entries.append({"start": at, "end": at + 1, "title": f"【点】{label}",
                        "_kind": 1})
    if dropped_marks:
        notes.append(f"有 {dropped_marks} 个打点对应的录像缺失，没写进章节里。")

    entries.sort(key=lambda e: (e["start"], e["_kind"]))
    for e in entries:
        e.pop("_kind", None)
    return entries, notes


def _apply_chapters(ffmpeg: str, out_path: str, entries: List[dict]) -> dict:
    """把章节元数据写进已经合并好的文件。

    **写不进去不能让导出失败**：视频本身是对的,章节只是锦上添花（与"增强只管
    排版,关掉之后文档必须仍然是对的"同一条口径）。所以这里**不抛异常**,失败
    只回一句话让调用方当警告处理。

    与 `remux_clip` 同规矩：先写到临时文件、校验过了才 `os.replace` 换上去，
    任何一步不成，`out_path` 原样留着（已经合并好的那份不会因为章节写失败
    而受损）。
    """
    if not entries:
        return {"ok": True, "count": 0, "message": ""}
    folder = os.path.dirname(out_path) or "."
    pid = os.getpid()
    meta_path = os.path.join(folder, f".{os.path.basename(out_path)}-chapters-{pid}.txt")
    ext = os.path.splitext(out_path)[1] or ".webm"
    tmp_path = os.path.join(folder, f".{os.path.basename(out_path)}-chapters-{pid}{ext}")
    try:
        with open(meta_path, "w", encoding="utf-8") as fh:
            fh.write(_ffmetadata_text(entries))
        r = _run([ffmpeg, "-v", "error", "-y", "-i", out_path, "-i", meta_path,
                  "-map_metadata", "1", "-codec", "copy", tmp_path], MERGE_TIMEOUT)
        if not r["ok"]:
            return {"ok": False, "count": 0, "message": f"章节没写成：{r['message']}"}
        if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) <= 0:
            return {"ok": False, "count": 0, "message": "章节没写成：产物是空的。"}
        os.replace(tmp_path, out_path)
        return {"ok": True, "count": len(entries), "message": ""}
    except OSError as e:
        return {"ok": False, "count": 0, "message": f"章节没写成：{e}"}
    finally:
        for p in (meta_path, tmp_path):
            try:
                os.remove(p)
            except OSError:
                pass


def _concat_line(path: str) -> str:
    """concat 清单文件里的一行。

    ffmpeg 的 concat demuxer 认 `file '路径'`，**单引号里的单引号要写成
    `'\\''`**（收尾、转义一个、再起头）。中文和空格在单引号里不用管，但用户起
    的记录名什么字符都可能有，撇号并不稀奇。
    """
    return "file '{}'\n".format(str(path).replace("'", "'\\''"))


def merge_clips(clips: List[dict], out_path: str, with_mic: bool = False,
                with_sys: bool = True,
                chapters: Optional[List[dict]] = None,
                marks: Optional[List[dict]] = None,
                progress: Optional[Callable[[str], None]] = None) -> dict:
    """把几段合并成一个普通 webm。

    `clips` 每项 `{path, mic_path, sys_path, offset_ms, duration_ms}`
    （后两个是这一段在**墙钟轴**上的起点与时长，`chapters`/`marks` 换算
    章节位置要用；不传章节时可以不给，不影响合并本身）。两步都是
    `-c copy`：先逐段把画面与选中的声音合到一起（画面与两路声音是**分开录的
    三个文件**，见 `test_rec_clips`），再把这几段按录制顺序接起来。

    ## 章节元数据（`chapters`/`marks`，都可以不给）

    合并成单个文件之后,原来"多段+打点"的导航就没了——客户拿到手是一个普通
    视频,自己的播放器一放到底。给的话就把它们写成 ffmpeg 的章节元数据
    (`;FFMETADATA1`),VLC/PotPlayer/IINA 都认,能按段/按打点跳转;不给或者
    写不进去,产出的仍是一个能正常播放的普通视频，只是没有章节。

    `chapters` 每项 `{start_ms, end_ms, title, requirement_seqs}`,
    `marks` 每项 `{at_ms, label}`——**都是墙钟轴上的原始值,不是媒体轴**。
    换算成媒体轴上的位置由本函数内部完成(`_wall_to_media_ms`),用的是
    合并这一趟**量出来的**同一份 `media`(见下),调用方不用、也不该自己再
    算一遍时间轴(见 `_wall_to_media_ms` 的文档字符串)。

    **章节写入失败只进返回值的 `chapters.message`,不影响 `ok`**：合并本身
    成了,视频就是对的,章节只是锦上添花（见 `_apply_chapters`）。

    ## 声音带哪一路由调用方勾，这里不替他判断

    **麦克风那一路里是测试人员与客户的对话**，发给客户之前应该是一次有意识的
    选择，所以 `with_mic` **默认 False**——"忘了取消"和"想清楚了要带"不该是
    同一个结果。系统声音默认带上：那是被测系统自己发出的提示音与报警声，本来
    就是测试过程的一部分，客户看操作过程时也指望听得到，没有隐私问题。

    **暂停期间录的那份音频压根到不了这里**：它存在另一张表
    （`test_rec_pause_audio`），调用方传进来的 `clips` 里没有它的位置——用户
    原话"很有可能有些不宜摆在明面上的讨论"。这不是一个开关，是结构上就够不着。

    ## 一路声音要么全段都有，要么整个不带

    concat demuxer 要求各段的轨道构成一致，中间某段少一条音轨会当场失败。
    所以先数一遍，不是每段都有的那一路整个不带，**并把这件事报出来**——
    那些文件照样在文件夹里，客户用多段播放器仍旧听得到。

    返回 `{ok, message, media_durations_ms, audio, notes}`。
    `media_durations_ms` 是**每段实际量出来的媒体时长**，给调用方换算时间轴用：
    打点挂在墙钟轴上，而合并出来的文件是按媒体时长首尾相接的，**两者每段差
    0.15~0.3 秒**（实测数字见 remux_clip 的注释）。多段播放器里这个差不累积
    （每段各自 `at_ms - offset_ms` 落进本段），合并之后却会一段段累加——
    十段下来就是两秒。所以这个值必须是真量的，不能拿库里的墙钟顶替。
    """
    env = ffmpeg_status("几段就合并不成一个文件")
    if not env["ok"]:
        return {"ok": False, "message": env["note"], "notes": [], "media_durations_ms": []}
    if not clips:
        return {"ok": False, "message": "没有可合并的段。", "notes": [], "media_durations_ms": []}

    notes: List[str] = []
    # 选中且**每段都有**的那一路。两路都勾时只能带一路：一个 webm 里塞两条音轨，
    # 绝大多数播放器只放第一条，客户听到的是哪一路全看他用什么软件打开——而这
    # 正是"合并成一个普通文件"要消灭的不确定性。要把两路混成一条得**重新编码**
    # （`-c copy` 就用不上了，一小时的录像要跑几分钟），不值当，所以按
    # "麦克风优先"取一路：勾了麦克风就是奔着那几句口述来的。
    wanted = [k for k, on in (("mic", with_mic), ("sys", with_sys)) if on]
    kind = ""
    for k in wanted:
        have = sum(1 for c in clips if (c.get(f"{k}_path") or "").strip()
                   and os.path.isfile(c[f"{k}_path"]))
        if have == len(clips):
            kind = k
            break
        label = "麦克风" if k == "mic" else "系统声音"
        if have:
            notes.append(f"合并的那份没带{label}：{len(clips)} 段里只有 {have} 段录到了它，"
                         "几段的音轨对不齐就合并不了。那几个声音文件单独留在"
                         "导出的文件夹里，用播放器打开能听。")
        else:
            notes.append(f"合并的那份没带{label}：这一场没有录到。")
    if len(wanted) > 1 and kind:
        got = "麦克风" if kind == "mic" else "系统声音"
        other = "系统声音" if kind == "mic" else "麦克风"
        notes.append(f"合并的那份只带了{got}：一个视频文件里放两条音轨，多数播放器"
                     f"只放得出第一条，反而说不准听到的是哪一路。{other}的文件"
                     "单独留在导出的文件夹里，用播放器打开能听。")

    tmpdir = tempfile.mkdtemp(prefix=".merge-", dir=os.path.dirname(out_path) or ".")
    parts: List[str] = []
    try:
        for i, c in enumerate(clips):
            video = c.get("path") or ""
            if not os.path.isfile(video):
                return {"ok": False, "message": f"第 {i + 1} 段的文件不在了：{video}",
                        "notes": notes, "media_durations_ms": []}
            part = video
            if kind:
                if progress:
                    progress(f"正在给第 {i + 1}/{len(clips)} 段配上声音…")
                part = os.path.join(tmpdir, f"{i:04d}.webm")
                # `-map` 点名各取一条，免得源文件里万一还有别的轨道跟着混进来。
                # **不加 `-shortest`**：两路是同起同止录的，长短本来就该一样；
                # 加了反而会在声音早停零点几秒时把画面也截掉。
                r = _run([env["ffmpeg"], "-v", "error", "-y", "-i", video,
                          "-i", c[f"{kind}_path"], "-map", "0:v:0", "-map", "1:a:0",
                          "-c", "copy", part], MERGE_TIMEOUT)
                if not r["ok"]:
                    notes.append(f"合并的那份没带声音（{r['message']}）。")
                    kind = ""
                    part = video
            parts.append(part)

        # 逐段量真实媒体时长（换算时间轴要用）。**量的是要合进去的那一份**。
        #
        # 量不出来是**常态不是异常**：`MediaRecorder` 录出来的 webm 本来就没有
        # 时长（录完不回头补文件头），录制那一步的重封装是后加的，之前录的、
        # 以及那一次重封装没成的，都还是原样。所以这里**先就地重封装一份到临时
        # 目录再量**，而不是当场放弃——放弃就等于"老记录一概合并不了"。
        # 已经有时长的（正常路径）不会走进这一支，不白拷一遍。
        media: List[int] = []
        for i, p in enumerate(parts):
            d = probe_duration_ms(p)
            if not d:
                if progress:
                    progress(f"正在给第 {i + 1}/{len(parts)} 段补上时长…")
                fixed = os.path.join(tmpdir, f"{i:04d}-fixed.webm")
                r = _run([env["ffmpeg"], "-v", "error", "-y", "-i", p,
                          "-c", "copy", fixed], MERGE_TIMEOUT)
                if r["ok"]:
                    d = probe_duration_ms(fixed)
                    if d:
                        parts[i] = fixed
            if not d:
                return {"ok": False, "message": "合并前量不出某一段的时长，没敢合（怕打点错位）。",
                        "notes": notes, "media_durations_ms": []}
            media.append(d)

        if progress:
            progress(f"正在把 {len(parts)} 段接成一个文件…"
                     if len(parts) > 1 else "正在重新封装…")
        if len(parts) == 1:
            # 只有一段时"合并"就是重封装一遍到目标位置：原件多半没有时长与 cues
            r = _run([env["ffmpeg"], "-v", "error", "-y", "-i", parts[0],
                      "-c", "copy", out_path], MERGE_TIMEOUT)
        else:
            listfile = os.path.join(tmpdir, "concat.txt")
            with open(listfile, "w", encoding="utf-8") as fh:
                fh.write("".join(_concat_line(p) for p in parts))
            # `-safe 0`：清单里是绝对路径，不放开的话 ffmpeg 以"不安全的文件名"为由拒绝
            r = _run([env["ffmpeg"], "-v", "error", "-y", "-f", "concat", "-safe", "0",
                      "-i", listfile, "-c", "copy", out_path], MERGE_TIMEOUT)
        if not r["ok"]:
            try:
                os.remove(out_path)
            except OSError:
                pass   # 半截产物删不掉就留着，反正下面报的是失败
            return {"ok": False, "message": r["message"], "notes": notes,
                    "media_durations_ms": []}

        # ---------- 章节元数据（可选，失败不影响上面已经合好的视频）----------
        chapter_result = {"ok": True, "count": 0, "message": ""}
        entries, chapter_notes = _chapter_entries(clips, media, chapters, marks)
        notes.extend(chapter_notes)
        if entries:
            if progress:
                progress("正在把段与打点写成章节…")
            chapter_result = _apply_chapters(env["ffmpeg"], out_path, entries)
            if not chapter_result["ok"]:
                notes.append(chapter_result["message"])

        return {"ok": True, "message": "", "media_durations_ms": media,
                "audio": kind, "notes": notes, "chapters": chapter_result}
    finally:
        # 逐段配声音的中间产物（可能有好几个 G）连同清单文件一起收拾掉。
        # **整个目录删**：里面除了分段还有 concat.txt，逐个删的话 rmdir 必然
        # 失败，留下一个空壳目录堆在用户的产物目录里。
        shutil.rmtree(tmpdir, ignore_errors=True)
