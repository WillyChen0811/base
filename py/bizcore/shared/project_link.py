"""「项目目录是符号链接」唯一放行的情况（XXYI 项目文件同步 设计 12.6）。

XXYI 里点了「开始同步」的项目被挪到同步目录（``projfiles.sync_dir``），桌面工作目录
（``local.work_dir``）原位置留一个符号链接指向它。各处「项目根是链接就拒绝」
只放宽这一种：**指向同步目录里对应位置的项目根链接**；项目里面任何一级、
指向别处的、二级链接、年月层的链接照旧拒绝。

判据在 ``pybase.archive.mirror_link``（与 XXYI 共用一份），这里只给本项目的层数、年月层和设置文件。

工作目录与同步目录从 ``~/.xxyi/projfiles-settings.json`` 读（键 ``work_dir``、
``sync_dir``，XXYI 的设置窗口改了就会写这份文件）；**读不到就不放行**，一律按原来的规矩拒绝
——没装 XXYI 的机器上这个文件不存在，行为和以前完全一样。

「年月层的链接照旧拒绝」在这里落地：年月层认作「目录名是 4 或 6 位纯数字」，链接自己占着年月层位置的一律不放行。
"""
import os

from pybase.archive.mirror_link import is_mirrored_link, read_dir_pair

FILENAME = "projfiles-settings.json"


def settings_path(path: str = None) -> str:
    return path or os.path.join(os.path.expanduser("~"), ".xxyi", FILENAME)


def read_dirs(path: str = None):
    """从 projfiles-settings.json 读 ``(work_dir, sync_dir)``；读不到 → ``(None, None)``（按不放行处理）。"""
    return read_dir_pair(settings_path(path), "work_dir", "sync_dir")


def _year_layer(name: str) -> bool:
    """年月层目录名：4 或 6 位纯数字。"""
    return name.isdigit() and len(name) in (4, 6)


def allowed_project_link(p, dirs=None) -> bool:
    """项目根**只**允许是指向同步目录里对应位置的链接（判据见 ``pybase.archive.mirror_link``）。

    ``dirs=(work_dir, sync_dir)`` 可显式传入（测试用）；缺省现读设置文件。
    """
    work, sync = dirs if dirs is not None else read_dirs()
    return is_mirrored_link(p, work, sync, max_depth=2, reject_name=_year_layer)
