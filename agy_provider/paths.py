"""Shared authorized session data root and Windows filesystem paths."""

import os
import re
import shutil
import stat
import time
from pathlib import Path

_NAMESPACE_RE = re.compile(r"^[0-9a-f]{16}$")
_MAX_CLEANUP_SCAN_ENTRIES = 1024


def _real_dir_stat(entry: os.DirEntry) -> os.stat_result | None:
    """仅返回真实目录的元数据，显式拒绝符号链接与 Windows 重解析点。"""
    try:
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            return None
        info = entry.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        return None
    return info


def windows_long_path(path: Path) -> Path:
    """在 Windows 上转换为扩展长度绝对路径，且不解析符号链接。"""
    if os.name != "nt":
        return path
    value = os.fspath(path)
    if value.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    # 添加前缀前先规范化相对路径、分隔符和点号组件：Win32 对扩展路径会跳过该规范化。
    value = os.path.abspath(value)
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def plugin_data_root(base: Path | None = None) -> Path:
    if base is None:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
        except ImportError:
            # 独立 CLI 模式：从 AstrBot 工作目录推导，或由调用方显式传入。
            base = Path.cwd() / "data" / "plugin_data"
        else:
            base = Path(get_astrbot_plugin_data_path())
    return base / "astrbot_plugin_antigravity_acp"


def remove_tree_robust(path: Path, *, strict: bool = False) -> None:
    """在线程中删除隔离目录；在 Windows 上对短暂的子进程句柄释放延迟做有界重试。"""
    target = windows_long_path(path)
    attempts = 6 if os.name == "nt" else 1
    for idx in range(attempts):
        if idx == attempts - 1 and not strict:
            shutil.rmtree(target, ignore_errors=True)
            return
        try:
            shutil.rmtree(target)
            return
        except FileNotFoundError:
            if not target.exists():
                return
            if idx == attempts - 1:
                raise
        except OSError:
            if idx == attempts - 1:
                raise
        time.sleep(0.03 * (idx + 1))


def cleanup_stale_dirs(
    root: Path,
    *,
    active_names: set[str] | frozenset[str] = frozenset(),
    stop=None,
    min_age_seconds: float = 3600.0,
    now: float | None = None,
    max_entries: int = _MAX_CLEANUP_SCAN_ENTRIES,
) -> int:
    """清理插件隔离数据根下因异常退出遗留的陈旧临时目录，绝不触碰外部或活跃目录。"""
    root = windows_long_path(root)
    try:
        root_info = os.lstat(root)
    except OSError:
        return 0
    if not stat.S_ISDIR(root_info.st_mode) or (
        getattr(root_info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    ):
        return 0
    current = time.time() if now is None else now
    budget = max(0, int(max_entries))
    scanned = 0
    removed = 0
    try:
        with os.scandir(root) as root_iter:
            entries = []
            for entry in root_iter:
                if scanned >= budget:
                    break
                scanned += 1
                entries.append(entry)
    except OSError:
        return 0
    for entry in entries:
        if stop is not None and stop.is_set():
            break
        try:
            info = _real_dir_stat(entry)
            if info is None:
                continue
            name = entry.name
            if name.startswith(("preflight-", "login-")):
                if name not in active_names and current - info.st_mtime >= min_age_seconds:
                    shutil.rmtree(entry.path, ignore_errors=True)
                    if not os.path.lexists(entry.path):
                        removed += 1
            elif _NAMESPACE_RE.fullmatch(name):
                if scanned >= budget:
                    continue
                try:
                    with os.scandir(entry.path) as sub_iter:
                        sub_entries = []
                        for sub in sub_iter:
                            if scanned >= budget:
                                break
                            scanned += 1
                            sub_entries.append(sub)
                except OSError:
                    continue
                for sub in sub_entries:
                    if stop is not None and stop.is_set():
                        return removed
                    try:
                        sub_info = _real_dir_stat(sub)
                        if (
                            sub_info is not None
                            and sub.name.startswith("runtime-")
                            and sub.name not in active_names
                            and current - sub_info.st_mtime >= min_age_seconds
                        ):
                            shutil.rmtree(sub.path, ignore_errors=True)
                            if not os.path.lexists(sub.path):
                                removed += 1
                    except OSError:
                        continue
                try:
                    os.rmdir(entry.path)
                except OSError:
                    pass
        except OSError:
            continue
    return removed
