"""跨重启会话的脱敏绑定、认证代次和隔离目录管理。"""

import hashlib
import json
import math
import os
import re
import secrets
import stat
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from weakref import WeakValueDictionary

from .messages import digest
from .paths import remove_tree_robust, windows_long_path

RESUME_SCHEMA_VERSION = 1
RESUME_TTL_SECONDS = 86400
MAX_HOST_EXPECTED_HASHES = 4096
MAX_PERSISTED_PER_INSTANCE_FLOOR = 16
_LOCK = threading.RLock()
_ACTIVE_BY_ROOT = WeakValueDictionary()


def is_safe_session_id(value) -> bool:
    return (isinstance(value, str) and value != "." and ".." not in value
            and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) is not None)


def is_safe_slot_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"slot-[0-9a-f]{32}", value) is not None


def is_sha256_hex(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _epoch(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def policy_fingerprint(settings, *, allow_builtins, read_allowed, search_allowed, has_mcp) -> str:
    return digest({
        "agy_customizations_mode": settings.agy_customizations_mode,
        "session_reuse_mode": settings.session_reuse_mode,
        "enable_tools": settings.enable_tools,
        "builtin_read_file": settings.builtin_read_file,
        "builtin_search_web": settings.builtin_search_web,
        "enable_images": settings.enable_images,
        "eager_mcp_tools": settings.eager_mcp_tools,
        "allow_builtins": allow_builtins,
        "read_allowed": read_allowed,
        "search_allowed": search_allowed,
        "has_mcp": has_mcp,
    })


def _link(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory(path: Path, *, private=True) -> bool:
    info = path.lstat()
    return (stat.S_ISDIR(info.st_mode) and not _link(info)
            and (not private or os.name != "posix"
                 or (info.st_uid == os.getuid() and not info.st_mode & 0o022)))


def _safe_parents(path: Path) -> bool:
    return all(_directory(p, private=False) for p in path.absolute().parents)


def _bounded_read(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if (_link(info) or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or info.st_size > limit):
        raise ValueError

    def opener(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0))

    with open(path, "rb", opener=opener) as stream:
        if os.name == "posix" and not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data


def file_sha256(path: Path) -> str | None:
    if path.name.casefold() == "antigravity-oauth-token":
        return None
    try:
        return hashlib.sha256(_bounded_read(windows_long_path(path), 1024 * 1024)).hexdigest()
    except (OSError, ValueError):
        return None


def scrub_auth_file(home: Path) -> None:
    """进程退出后或恢复启动前，仅删除隔离目录中的认证路径。"""
    home = windows_long_path(home)
    try:
        if not _safe_parents(home) or not _directory(home) or not _directory(home / "agy"):
            raise OSError("隔离认证目录不安全。")
    except FileNotFoundError:
        return
    (home / "agy" / "antigravity-oauth-token").unlink(missing_ok=True)


def verify_persisted_home(resume_root: Path, slot_id: str) -> Path | None:
    if not is_safe_slot_id(slot_id):
        return None
    root = windows_long_path(resume_root)
    home = root / slot_id
    try:
        if (not _safe_parents(root)
                or not all(_directory(p) for p in (root, home, home / "agy", home / "workspace"))
                or home.resolve(strict=True).parent != root.resolve(strict=True)):
            return None
        return home
    except (OSError, RuntimeError):
        return None


def _write_json(path: Path, data: dict) -> None:
    if os.name == "nt":
        # Windows 上临时文件创建可能将目录拒绝访问误当成重名而长时间重试。
        with os.scandir(path.parent):
            pass
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    )
    temp = Path(stream.name)
    try:
        with stream:
            temp.chmod(0o600)
            json.dump(data, stream, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class AuthEpochStore:
    """同一插件数据根的所有实例共用登录代次。"""

    @staticmethod
    def rotate_epoch(data_root: Path) -> str:
        with _LOCK:
            root = windows_long_path(data_root)
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not _safe_parents(root) or not _directory(root):
                raise OSError("认证代次目录不安全。")
            epoch = secrets.token_hex(16)
            _write_json(root / "auth-epoch-v1.json", {"epoch": epoch})
            return epoch

    @staticmethod
    def current_epoch(data_root: Path) -> str:
        with _LOCK:
            root = windows_long_path(data_root)
            try:
                if _safe_parents(root) and _directory(root):
                    data = json.loads(_bounded_read(root / "auth-epoch-v1.json", 1024))
                    if isinstance(data, dict) and _epoch(data.get("epoch")):
                        return data["epoch"]
            except (OSError, ValueError, RecursionError):
                pass
            return AuthEpochStore.rotate_epoch(root)


current_epoch = AuthEpochStore.current_epoch
rotate_epoch = AuthEpochStore.rotate_epoch


def _text(value, limit=128):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value.isprintable() and bool(value.strip()))


@dataclass(frozen=True)
class PersistedSessionRecord:
    schema_version: int
    slot_id: str
    acp_session_id: str
    session_key: str
    provider_id_hash: str
    instance_identity: str
    auth_epoch: str
    auth_bridge: bool
    cli_identity: list
    cli_version: str
    tier_id: str | None
    policy_fingerprint: str
    system_hash: str
    system_structured: bool
    agents_md_hash: str
    model: str
    effort: str
    tool_hash: str
    allow_builtins: bool
    read_allowed: bool
    search_allowed: bool
    has_mcp: bool
    had_transient: bool
    turn_counter: int
    host_expected: list[str]
    sent_window_hashes: list[str]
    sent_window_omitted: int
    sent_window_hash: str
    created_at: float
    updated_at: float
    expires_at: float

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict) or raw.keys() != cls.__annotations__.keys():
            return None
        r = cls(**raw)
        if (type(r.schema_version) is not int or r.schema_version != RESUME_SCHEMA_VERSION
                or not is_safe_slot_id(r.slot_id) or not is_safe_session_id(r.acp_session_id)
                or not _epoch(r.auth_epoch) or not _text(r.instance_identity)
                or not _text(r.cli_version, 256) or not _text(r.model, 256)
                or not _text(r.effort, 64) or (r.tier_id is not None and not _text(r.tier_id))):
            return None
        if any(type(v) is not bool for v in (
            r.auth_bridge, r.system_structured, r.allow_builtins, r.read_allowed,
            r.search_allowed, r.has_mcp, r.had_transient,
        )):
            return None
        if (not isinstance(r.cli_identity, list) or len(r.cli_identity) != 6
                or not _text(r.cli_identity[0], 32768)
                or any(type(v) is not int for v in r.cli_identity[1:])):
            return None
        if (not all(is_sha256_hex(v) for v in (
                r.session_key, r.provider_id_hash, r.policy_fingerprint, r.agents_md_hash))
                or any(v != "" and not is_sha256_hex(v) for v in (
                    r.system_hash, r.tool_hash, r.sent_window_hash))):
            return None
        if (type(r.turn_counter) is not int or r.turn_counter < 1
                or type(r.sent_window_omitted) is not int or r.sent_window_omitted < 0):
            return None
        for hashes, minimum in ((r.host_expected, 1), (r.sent_window_hashes, 0)):
            if (not isinstance(hashes, list) or not minimum <= len(hashes) <= MAX_HOST_EXPECTED_HASHES
                    or not all(map(is_sha256_hex, hashes))):
                return None
        for value in (r.created_at, r.updated_at, r.expires_at):
            if type(value) not in (float, int) or not 0 <= value < 1e12 or not math.isfinite(value):
                return None
        if not r.created_at <= r.updated_at < r.expires_at <= r.updated_at + RESUME_TTL_SECONDS:
            return None
        return r


def _remove(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if _link(info):
        if stat.S_ISDIR(info.st_mode):
            path.rmdir()
        else:
            path.unlink()
    elif stat.S_ISDIR(info.st_mode):
        remove_tree_robust(path, strict=True)
    else:
        path.unlink()


class ResumeStore:
    """同一进程共享锁，索引原子替换后才发布内存视图。"""

    def __init__(self, resume_root: Path, *, max_slots: int = 16, clock=time.time):
        self.root = windows_long_path(resume_root)
        self.index = self.root / "index-v1.json"
        self.max_slots = max_slots
        self.clock = clock
        # 热重载期间两个运行时可能短暂重叠，清理孤儿时必须保留双方在用的目录。
        with _LOCK:
            self.active_slots = _ACTIVE_BY_ROOT.setdefault(self.root.absolute(), set())
        self._records = {}
        self._revision = None

    def _root_ready(self, *, create=False):
        if create:
            self.root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            if not _safe_parents(self.root):
                raise OSError("恢复目录的父路径不安全。")
            if _directory(self.root):
                return True
            _remove(self.root)
        except FileNotFoundError:
            pass
        if create:
            self.root.mkdir(mode=0o700)
        return create

    def _load(self):
        if not self._root_ready():
            self._records, self._revision = {}, None
            return
        try:
            info = self.index.lstat()
            revision = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
            if self._revision == revision and not _link(info):
                return
            data = json.loads(_bounded_read(self.index, 64 * 1024 * 1024))
            if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
                    or data["schema_version"] != RESUME_SCHEMA_VERSION
                    or not isinstance(data.get("records"), dict)):
                raise ValueError
            records = {}
            slots = set()
            for key, raw in data["records"].items():
                record = PersistedSessionRecord.from_dict(raw)
                if record is None or record.session_key != key:
                    continue
                if record.slot_id in slots:
                    raise ValueError
                slots.add(record.slot_id)
                records[key] = record
            if len(records) != len(data["records"]):
                self._commit(records)
            else:
                self._records, self._revision = records, revision
        except FileNotFoundError:
            self._records, self._revision = {}, None
        except (ValueError, RecursionError):
            _remove(self.index)
            self._commit({})

    def _commit(self, records):
        self._root_ready(create=True)
        _write_json(self.index, {
            "schema_version": RESUME_SCHEMA_VERSION,
            "records": {key: record.to_dict() for key, record in records.items()},
        })
        self._records, self._revision = records, None

    def allocate_slot(self) -> tuple[str, Path]:
        with _LOCK:
            self._root_ready(create=True)
            slot = "slot-" + uuid.uuid4().hex
            home = self.root / slot
            home.mkdir(mode=0o700)
            return slot, home

    def get(self, session_key: str) -> PersistedSessionRecord | None:
        with _LOCK:
            self._load()
            return self._records.get(session_key)

    def save(self, record: PersistedSessionRecord, *, protected_slots=frozenset()) -> list[str]:
        with _LOCK:
            record = PersistedSessionRecord.from_dict(record.to_dict())
            if record is None:
                raise ValueError("恢复绑定格式无效。")
            self._load()
            records = self._records.copy()
            previous = records.pop(record.session_key, None)
            if any(item.slot_id == record.slot_id for item in records.values()):
                raise ValueError("恢复槽位已绑定。")
            records[record.session_key] = record
            evicted = []
            if previous and previous.slot_id != record.slot_id and previous.slot_id not in protected_slots:
                evicted.append(previous.slot_id)
            for item in sorted(records.values(), key=lambda item: item.updated_at):
                if len(records) <= self.max_slots:
                    break
                if item.slot_id not in protected_slots:
                    del records[item.session_key]
                    evicted.append(item.slot_id)
            self._commit(records)
            for slot in evicted:
                self.delete_slot_dir(slot)
            return evicted

    def delete(self, session_key: str, *, delete_dir: bool = True, slot_id: str | None = None) -> bool:
        with _LOCK:
            self._load()
            record = self._records.get(session_key)
            if record and (slot_id is None or record.slot_id == slot_id):
                records = self._records.copy()
                del records[session_key]
                self._commit(records)
                if delete_dir:
                    self.delete_slot_dir(record.slot_id)
                return True
            if (delete_dir and is_safe_slot_id(slot_id)
                    and not any(r.slot_id == slot_id for r in self._records.values())):
                self.delete_slot_dir(slot_id)
                return True
            return False

    def delete_slot_dir(self, slot_id: str) -> None:
        with _LOCK:
            if is_safe_slot_id(slot_id) and self._root_ready():
                _remove(self.root / slot_id)
                with suppress(OSError):
                    self.root.rmdir()

    def purge_all(self, *, active_slots=frozenset()) -> None:
        with _LOCK:
            self._records, self._revision = {}, None
            if os.path.lexists(self.root) and _safe_parents(self.root):
                if active_slots and _directory(self.root):
                    # 登录切换立即撤销所有绑定，仍被子进程占用的目录由退役路径删除。
                    for path in self.root.iterdir():
                        if path.name not in active_slots:
                            _remove(path)
                else:
                    _remove(self.root)

    def prune_expired(self, *, active_slots=frozenset(), now: float | None = None) -> int:
        with _LOCK:
            self._load()
            if not self._root_ready():
                return 0
            now = self.clock() if now is None else now
            kept = {
                key: r for key, r in self._records.items()
                if r.expires_at > now and r.updated_at <= now
                and verify_persisted_home(self.root, r.slot_id) is not None
            }
            if len(kept) != len(self._records):
                self._commit(kept)
            protected = active_slots | {r.slot_id for r in kept.values()}
            removed = 0
            for path in self.root.iterdir():
                if path.name.startswith("slot-") and path.name not in protected:
                    _remove(path)
                    removed += 1
            return removed
