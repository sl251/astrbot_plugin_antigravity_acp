"""跨重启会话的脱敏绑定、认证代次和隔离目录管理。"""

import errno
import hashlib
import json
import math
import os
import re
import secrets
import stat
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from weakref import WeakValueDictionary

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .messages import digest
from .paths import remove_tree_robust, windows_long_path

RESUME_SCHEMA_VERSION = 1
RESUME_TTL_SECONDS = 86400
MAX_HOST_EXPECTED_HASHES = 4096
MAX_PERSISTED_PER_INSTANCE_FLOOR = 16
_DIR_FD = os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW")
_INDEX_LIMIT = 16 * 1024 * 1024
_LOCK_TIMEOUT_SECONDS = 3.0
_LOCK_POLL_INTERVAL = 0.01
_EPOCH_LOCK = threading.Lock()
_INDEX_LOCK = threading.RLock()
_SLOT_LOCK = threading.Lock()
_AUTH_STATE_LOCK = threading.Lock()
_ACTIVE_BY_ROOT = WeakValueDictionary()
_DISABLED_DATA_ROOTS: set[Path] = set()
_PENDING_EPOCH_ROTATIONS: dict[Path, int] = {}
_EPOCH_ROTATION_WAITERS: dict[Path, set[object]] = {}


def disable_resume_for_data_root(data_root):
    root = windows_long_path(data_root).absolute()
    with _AUTH_STATE_LOCK:
        _DISABLED_DATA_ROOTS.add(root)


def is_resume_disabled_for_data_root(data_root) -> bool:
    root = windows_long_path(data_root).absolute()
    with _AUTH_STATE_LOCK:
        return root in _DISABLED_DATA_ROOTS


def begin_epoch_rotation(data_root, token=None):
    root = windows_long_path(data_root).absolute()
    with _AUTH_STATE_LOCK:
        if token is not None:
            waiters = _EPOCH_ROTATION_WAITERS.setdefault(root, set())
            if token in waiters:
                return
            waiters.add(token)
        _PENDING_EPOCH_ROTATIONS[root] = _PENDING_EPOCH_ROTATIONS.get(root, 0) + 1


def finish_epoch_rotation(data_root, token=None, *, failed=False):
    root = windows_long_path(data_root).absolute()
    with _AUTH_STATE_LOCK:
        if failed:
            _DISABLED_DATA_ROOTS.add(root)
        count = _PENDING_EPOCH_ROTATIONS.get(root, 0)
        waiters = _EPOCH_ROTATION_WAITERS.get(root, set())
        if token is not None:
            if token not in waiters:
                return
            waiters.remove(token)
            if not waiters:
                del _EPOCH_ROTATION_WAITERS[root]
        elif count <= len(waiters):
            # 无句柄的轮换只能撤销自己的计数。
            return
        if count == 1:
            del _PENDING_EPOCH_ROTATIONS[root]
        else:
            _PENDING_EPOCH_ROTATIONS[root] = count - 1


def is_epoch_rotation_pending(data_root) -> bool:
    root = windows_long_path(data_root).absolute()
    with _AUTH_STATE_LOCK:
        return root in _PENDING_EPOCH_ROTATIONS


def pending_epoch_rotations(data_root) -> tuple:
    root = windows_long_path(data_root).absolute()
    with _AUTH_STATE_LOCK:
        return tuple(_EPOCH_ROTATION_WAITERS.get(root, ()))


def is_safe_session_id(value) -> bool:
    return (isinstance(value, str) and value != "." and ".." not in value
            and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) is not None)


def is_safe_slot_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"slot-[0-9a-f]{32}", value) is not None


def is_sha256_hex(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _epoch(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def policy_fingerprint(settings, *, allow_builtins, read_allowed, search_allowed, has_mcp,
                       guardrails_hash: str = "") -> str:
    return digest({
        "guardrails_hash": guardrails_hash,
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


def _check_directory(info, private):
    if (not stat.S_ISDIR(info.st_mode) or _link(info)
            or private and os.name == "posix"
            and (info.st_uid != os.getuid() or info.st_mode & 0o022)):
        raise OSError("隔离目录不安全。")


@contextmanager
def _open_dir_nofollow(path: Path, *, private: bool = True):
    """从锚点逐级打开，系统祖先只允许受保护的根属主目录或带粘滞位的临时目录。"""
    path = path.absolute()
    if ".." in path.parts:
        raise OSError("目录路径无效。")
    if not _DIR_FD:
        def checked():
            if not _safe_parents(path):
                raise OSError("隔离目录父路径不安全。")
            info = path.lstat()
            _check_directory(info, private)
            return info

        before = checked()
        try:
            yield None
        finally:
            if not os.path.samestat(before, checked()):
                raise OSError("隔离目录已变化。")
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = None
    system_parent = True
    try:
        for index, part in enumerate(path.parts):
            child = os.open(part, flags, dir_fd=fd)
            if fd is not None:
                os.close(fd)
            fd = child
            info = os.fstat(fd)
            # 只对系统前缀区分公有目录，进入用户目录后每一级都按私有目录核验。
            system_parent = (
                system_parent and index < len(path.parts) - 1 and info.st_uid == 0
                and (not info.st_mode & 0o022 or (
                    info.st_mode & stat.S_ISVTX and Path(*path.parts[:index + 1]) in (Path("/tmp"), Path("/var/tmp"))
                ))
            )
            _check_directory(info, private and not system_parent)
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def _child_dir(parent, path: Path):
    if parent is None:
        with _open_dir_nofollow(path) as fd:
            yield fd
        return
    fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        _check_directory(os.fstat(fd), True)
        yield fd
    finally:
        os.close(fd)


def _regular(info, limit):
    if (_link(info) or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or info.st_size > limit):
        raise ValueError("文件类型、链接数或长度无效。")


def _bounded_read(path: Path, limit: int) -> bytes:
    with _open_dir_nofollow(path.parent) as fd:
        name = path if fd is None else path.name
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        _regular(info, limit)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
            finfo = os.fstat(stream.fileno())
            _regular(finfo, limit)
            if not os.path.samestat(info, finfo):
                raise ValueError("文件已变化。")
            data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件过大。")
    return data


def file_sha256(path: Path) -> str | None:
    if path.name.casefold() == "antigravity-oauth-token":
        return None
    try:
        return hashlib.sha256(_bounded_read(windows_long_path(path), 1024 * 1024)).hexdigest()
    except (OSError, ValueError):
        return None


def scrub_auth_file(home: Path) -> None:
    """只移除认证路径本身，允许末级为文件桥建立的符号链接。"""
    app = windows_long_path(home) / "agy"
    name = "antigravity-oauth-token"
    with suppress(FileNotFoundError):
        with _open_dir_nofollow(app) as fd:
            if fd is None:
                target = app / name
                info = target.lstat()
                if _link(info) and not stat.S_ISLNK(info.st_mode):
                    raise OSError("认证路径是未知重解析点。")
                target.unlink()
                if os.path.lexists(target):
                    raise OSError("认证路径仍存在。")
            else:
                os.unlink(name, dir_fd=fd)


def verify_persisted_home(resume_root: Path, slot_id: str) -> Path | None:
    if not is_safe_slot_id(slot_id):
        return None
    root = windows_long_path(resume_root)
    home = root / slot_id
    try:
        with _open_dir_nofollow(root) as root_fd, _child_dir(root_fd, home) as fd:
            with _child_dir(fd, home / "agy"), _child_dir(fd, home / "workspace"):
                return home
    except (OSError, ValueError, RuntimeError):
        return None


def _write_bytes(path: Path, raw: bytes, *, strict=False) -> None:
    with _open_dir_nofollow(path.parent) as fd:
        name = path if fd is None else path.name
        temp = path.with_name("." + secrets.token_hex(16) + ".tmp")
        if fd is not None:
            temp = temp.name

        def check_target():
            with suppress(FileNotFoundError):
                _regular(os.stat(name, dir_fd=fd, follow_symlinks=False), 1 << 63)

        if strict:
            check_target()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        handle = os.open(temp, flags, 0o600, dir_fd=fd)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                written = os.fstat(stream.fileno())
            if strict:
                check_target()
            if fd is None:
                if not _safe_parents(path) or not os.path.samestat(written, temp.lstat()):
                    raise OSError("临时文件已变化。")
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            final = os.stat(name, dir_fd=fd, follow_symlinks=False)
            _regular(final, 1 << 63)
            if not os.path.samestat(written, final):
                raise OSError("写入的文件已变化。")
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=fd)


def _write_json(path: Path, data: dict, *, strict=False) -> None:
    raw = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
    _write_bytes(path, raw, strict=strict)


def _encode_index(
    records: dict[str, "PersistedSessionRecord"],
    revoked: dict[str, float] | None = None,
) -> bytes:
    payload: dict[str, object] = {
        "schema_version": RESUME_SCHEMA_VERSION,
        "records": {key: record.to_dict() for key, record in records.items()},
    }
    if revoked:
        payload["revoked"] = revoked
    return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")


def ensure_strict_settings(home: Path) -> None:
    """启动旧轨迹之前无条件重建严格权限配置。"""
    _write_json(windows_long_path(home) / "agy" / "settings.json",
                {"toolPermission": "strict", "agentMode": ""}, strict=True)


@contextmanager
def _bounded_lock(lock):
    if not lock.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
        raise TimeoutError("获取进程内锁超时。")
    try:
        yield
    finally:
        lock.release()


def _acquire_file(path, *, blocking, timeout=_LOCK_TIMEOUT_SECONDS):
    """锁定后核对目录项，避免等候期间锁文件被换掉导致两个持有者。"""
    deadline = time.monotonic() + timeout
    while True:
        with suppress(FileNotFoundError):
            _regular(path.lstat(), 1)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        acquired = False
        try:
            info = os.fstat(fd)
            _regular(info, 1)
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.samestat(info, path.lstat()):
                acquired = True
                return fd
        except FileNotFoundError:
            pass
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
        finally:
            if not acquired:
                os.close(fd)
        if not blocking:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("获取跨进程文件锁超时。")
        time.sleep(min(_LOCK_POLL_INTERVAL, remaining))


def _release_file(fd, path=None):
    try:
        if path is not None and os.name != "nt":
            with suppress(OSError):
                if os.path.samestat(os.fstat(fd), path.lstat()):
                    path.unlink()
    finally:
        os.close(fd)
    if path is not None and os.name == "nt":
        # 其他进程持有句柄时 Windows 会拒绝删除。
        with suppress(OSError):
            path.unlink()


def _active_slots(root):
    """调用方持有槽位锁，同一目录的租约共用活跃集合。"""
    return _ACTIVE_BY_ROOT.setdefault(root.absolute(), set())


class SlotLease:
    """从分配或消费到子进程及目录清理结束，独占槽位。"""

    def __init__(self, path, slot_id, active, fd):
        self.path, self.slot_id, self.active, self.fd = path, slot_id, active, fd

    @classmethod
    def try_acquire(cls, resume_root, slot_id):
        if not is_safe_slot_id(slot_id):
            raise ValueError("槽位名称无效。")
        root = windows_long_path(resume_root)
        if not _SLOT_LOCK.acquire(blocking=False):
            return None
        try:
            active = _active_slots(root)
            if slot_id in active:
                return None
            active.add(slot_id)
        finally:
            _SLOT_LOCK.release()
        fd = None
        try:
            path = root / f".{slot_id}.lock"
            fd = _acquire_file(path, blocking=False)
            return cls(path, slot_id, active, fd) if fd is not None else None
        finally:
            if fd is None:
                with _SLOT_LOCK:
                    active.discard(slot_id)

    def release(self):
        with _SLOT_LOCK:
            if self.fd is None:
                return
            fd, self.fd = self.fd, None
        try:
            _release_file(fd, self.path)
        finally:
            with _SLOT_LOCK:
                self.active.discard(self.slot_id)


@contextmanager
def _epoch_lock(data_root):
    with _bounded_lock(_EPOCH_LOCK):
        root = windows_long_path(data_root)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not _safe_parents(root) or not _directory(root):
            raise OSError("认证代次目录不安全。")
        fd = _acquire_file(root / ".auth-epoch.lock", blocking=True, timeout=_LOCK_TIMEOUT_SECONDS)
        try:
            yield root / "auth-epoch-v1.json"
        finally:
            _release_file(fd)


def _new_epoch(path):
    epoch = secrets.token_hex(16)
    _write_json(path, {"epoch": epoch})
    return epoch


class AuthEpochStore:
    """同一插件数据根的所有实例共用登录代次。"""

    @staticmethod
    def rotate_epoch(data_root: Path) -> str:
        with _epoch_lock(data_root) as path:
            return _new_epoch(path)

    @staticmethod
    def current_epoch(data_root: Path) -> str:
        with _epoch_lock(data_root) as path:
            try:
                data = json.loads(_bounded_read(path, 1024))
                if isinstance(data, dict) and _epoch(data.get("epoch")):
                    return data["epoch"]
            except (OSError, ValueError, RecursionError):
                pass
            return _new_epoch(path)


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
    """在进程内和跨进程锁内完成索引事务，槽位租约独立于事务。"""

    def __init__(self, resume_root: Path, *, max_slots: int = 16, clock=time.time):
        self.root = windows_long_path(resume_root)
        self.index = self.root / "index-v1.json"
        self.max_slots = max_slots
        self.clock = clock
        # 热重载期间两个运行时可能短暂重叠，清理孤儿时必须保留双方在用的目录。
        with _SLOT_LOCK:
            self.active_slots = _active_slots(self.root)
        self._records = {}
        self._revoked: dict[str, float] = {}
        self._revision = None

    def _pruned_revoked(self, source: dict[str, float] | None = None, *, now: float | None = None) -> dict[str, float]:
        current = self.clock() if now is None else now
        raw = self._revoked if source is None else source
        kept = {
            key: float(ts)
            for key, ts in raw.items()
            if _text(key) and type(ts) in (int, float) and math.isfinite(ts)
            and 0 <= ts < 1e12 and current - float(ts) < RESUME_TTL_SECONDS
        }
        return self._bound_revoked(kept)

    def _bound_revoked(self, revoked: dict[str, float], *, keep: str | None = None) -> dict[str, float]:
        limit = max(64, self.max_slots * 4)
        if len(revoked) <= limit:
            return revoked
        ordered = sorted(revoked.items(), key=lambda pair: pair[1], reverse=True)
        bounded = dict(ordered[:limit])
        if keep and keep in revoked and keep not in bounded:
            oldest = min(bounded, key=lambda key: bounded[key])
            del bounded[oldest]
            bounded[keep] = revoked[keep]
        return bounded

    def _root_ready(self, *, create=False):
        if create:
            self.root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            if not _safe_parents(self.root):
                raise OSError("恢复目录的父路径不安全。")
            if _directory(self.root):
                return True
            if _link(self.root.lstat()):
                _remove(self.root)
            else:
                raise OSError("恢复目录不安全。")
        except FileNotFoundError:
            pass
        if create:
            self.root.mkdir(mode=0o700, exist_ok=True)
            if not _directory(self.root):
                raise OSError("恢复目录不安全。")
        return create

    @contextmanager
    def _transaction(self, *, create=False, purge=False, load=True):
        with _bounded_lock(_INDEX_LOCK):
            if not self._root_ready(create=create):
                self._records, self._revoked, self._revision = {}, {}, None
                yield False
                return
            path = self.root / ".index.lock"
            fd = _acquire_file(path, blocking=True, timeout=_LOCK_TIMEOUT_SECONDS)
            try:
                if load and not purge:
                    self._load()
                yield True
            finally:
                _release_file(fd, path if purge else None)
                if purge:
                    with suppress(OSError):
                        self.root.rmdir()

    def _load(self):
        try:
            info = self.index.lstat()
            revision = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
            if self._revision == revision and not _link(info):
                return
            data = json.loads(_bounded_read(self.index, _INDEX_LIMIT))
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
            raw_revoked = data.get("revoked", {})
            if not isinstance(raw_revoked, dict):
                raise ValueError
            revoked = self._pruned_revoked(raw_revoked)
            if len(records) != len(data["records"]) or len(revoked) != len(raw_revoked):
                self._commit(records, revoked=revoked)
            else:
                self._records, self._revoked, self._revision = records, revoked, revision
        except FileNotFoundError:
            self._records, self._revoked, self._revision = {}, {}, None
        except (ValueError, RecursionError):
            _remove(self.index)
            self._commit({}, revoked={})

    def _commit(self, records, *, encoded: bytes | None = None, revoked: dict[str, float] | None = None):
        next_revoked = self._pruned_revoked() if revoked is None else self._pruned_revoked(revoked)
        raw = _encode_index(records, next_revoked) if encoded is None else encoded
        if len(raw) > _INDEX_LIMIT:
            raise ValueError("恢复索引超出最大字节预算。")
        _write_bytes(self.index, raw)
        self._records, self._revoked, self._revision = records, next_revoked, None

    def allocate_slot(self) -> tuple[str, Path, SlotLease]:
        with self._transaction(create=True, load=False):
            slot = "slot-" + uuid.uuid4().hex
            home = self.root / slot
            lease = SlotLease.try_acquire(self.root, slot)
            if lease is None:
                raise OSError("恢复槽位已占用。")
            try:
                home.mkdir(mode=0o700)
                return slot, home, lease
            except BaseException:
                lease.release()
                raise

    def get(self, session_key: str) -> PersistedSessionRecord | None:
        with self._transaction():
            record = self._records.get(session_key)
            if record:
                lease = SlotLease.try_acquire(self.root, record.slot_id)
                if lease:
                    lease.release()
                    return record
            return None

    def consume(self, session_key: str):
        """获得生命周期锁后再撤销索引，避免重复消费。"""
        with self._transaction():
            record = self._records.get(session_key)
            if not record:
                return None
            lease = SlotLease.try_acquire(self.root, record.slot_id)
            if not lease:
                return None
            try:
                records = self._records.copy()
                del records[session_key]
                self._commit(records)
                return record, lease
            except BaseException:
                lease.release()
                raise

    def save(self, record: PersistedSessionRecord, *, protected_slots=frozenset()) -> list[str]:
        with self._transaction(create=True), ExitStack() as held:
            record = PersistedSessionRecord.from_dict(record.to_dict())
            if record is None:
                raise ValueError("恢复绑定格式无效。")
            records = self._records.copy()
            revoked = self._pruned_revoked()
            revoked_at = revoked.get(record.session_key, 0.0)
            if revoked_at and record.updated_at <= revoked_at:
                raise ValueError("存在更新的撤销记录，拒绝用过期检查点覆盖。")
            previous = records.get(record.session_key)
            if previous is not None and (
                (previous.slot_id != record.slot_id and previous.updated_at >= record.updated_at)
                or (previous.slot_id == record.slot_id and previous.updated_at > record.updated_at)
            ):
                raise ValueError("存在更新的恢复绑定，拒绝用过期检查点覆盖。")
            records.pop(record.session_key, None)
            revoked.pop(record.session_key, None)
            if any(item.slot_id == record.slot_id for item in records.values()):
                raise ValueError("恢复槽位已绑定。")
            records[record.session_key] = record
            evicted = []

            def reserve(slot):
                if slot in protected_slots:
                    return False
                lease = SlotLease.try_acquire(self.root, slot)
                if lease is None:
                    return False
                held.callback(lease.release)
                evicted.append(slot)
                return True

            if previous and previous.slot_id != record.slot_id and not reserve(previous.slot_id):
                raise ValueError("旧槽位正在使用，不能覆盖绑定。")
            ordered = sorted(records.values(), key=lambda item: item.updated_at)
            for item in ordered:
                if len(records) <= self.max_slots:
                    break
                if item.slot_id != record.slot_id and reserve(item.slot_id):
                    del records[item.session_key]
            if len(records) > self.max_slots:
                raise ValueError("恢复槽位数量超出上限，拒绝写入。")
            # 先按数量再按实际序列化字节预算执行 LRU 淘汰，确保写入后仍可被完整读回。
            encoded = _encode_index(records, revoked)
            if len(encoded) > _INDEX_LIMIT:
                for item in ordered:
                    if item.session_key not in records or item.slot_id == record.slot_id:
                        continue
                    if reserve(item.slot_id):
                        del records[item.session_key]
                        encoded = _encode_index(records, revoked)
                        if len(encoded) <= _INDEX_LIMIT:
                            break
            if len(encoded) > _INDEX_LIMIT:
                raise ValueError("恢复索引超出最大字节预算，拒绝写入。")
            self._commit(records, encoded=encoded, revoked=revoked)
            for slot in evicted:
                _remove(self.root / slot)
            return evicted

    def delete(self, session_key: str, *, delete_dir: bool = True,
               slot_id: str | None = None, owner: SlotLease | None = None,
               max_updated_at: float | None = None,
               require_revoked: bool = False) -> bool:
        with self._transaction() as ready:
            if not ready:
                return False
            record = self._records.get(session_key)
            revoked = self._pruned_revoked()
            if require_revoked:
                lease = None
                if record is not None:
                    if ((slot_id is not None and record.slot_id != slot_id)
                            or (max_updated_at is not None and record.updated_at > max_updated_at)):
                        raise OSError("存在更新或冲突的恢复绑定，无法安全撤销。")
                    owned = (not delete_dir and owner is not None and owner.fd is not None
                             and owner.slot_id == record.slot_id and owner.path.parent == self.root)
                    lease = None if owned else SlotLease.try_acquire(self.root, record.slot_id)
                    if not owned and not lease:
                        raise OSError("恢复槽位正被其他进程占用，无法撤销旧检查点。")
                try:
                    records = self._records.copy()
                    removed = records.pop(session_key, None) is not None
                    watermark = float(max_updated_at) if max_updated_at is not None else float(self.clock())
                    if math.isfinite(watermark) and 0 <= watermark < 1e12:
                        revoked[session_key] = max(revoked.get(session_key, 0.0), watermark)
                        revoked = self._bound_revoked(revoked, keep=session_key)
                    self._commit(records, revoked=revoked)
                    if removed and delete_dir:
                        _remove(self.root / record.slot_id)
                    return removed
                finally:
                    if lease:
                        lease.release()
            if (record and (slot_id is None or record.slot_id == slot_id)
                    and (max_updated_at is None or record.updated_at <= max_updated_at)):
                owned = (not delete_dir and owner is not None and owner.fd is not None
                         and owner.slot_id == record.slot_id and owner.path.parent == self.root)
                lease = None if owned else SlotLease.try_acquire(self.root, record.slot_id)
                if not owned and not lease:
                    return False
                try:
                    records = self._records.copy()
                    del records[session_key]
                    self._commit(records, revoked=revoked)
                    if delete_dir:
                        _remove(self.root / record.slot_id)
                    return True
                finally:
                    if lease:
                        lease.release()
            return False

    def _remove_idle(self, slot):
        lease = SlotLease.try_acquire(self.root, slot)
        if not lease:
            return False
        try:
            _remove(self.root / slot)
            return True
        finally:
            lease.release()

    def delete_slot_dir(self, slot_id: str) -> None:
        if is_safe_slot_id(slot_id):
            with self._transaction() as ready:
                if ready:
                    self._remove_idle(slot_id)

    def _clean_slots(self, protected):
        removed = 0
        for path in list(self.root.iterdir()):
            name = path.name
            if is_safe_slot_id(name) and name not in protected:
                removed += self._remove_idle(name)
            elif name.startswith(".slot-") and name.endswith(".lock"):
                slot = name[1:-5]
                if is_safe_slot_id(slot) and not os.path.lexists(self.root / slot):
                    lease = SlotLease.try_acquire(self.root, slot)
                    if lease:
                        lease.release()
        return removed

    def purge_all(self, *, active_slots=frozenset()) -> None:
        with self._transaction(purge=True) as ready:
            if ready:
                self._records, self._revoked, self._revision = {}, {}, None
                _remove(self.index)
                self._clean_slots(active_slots)

    def prune_expired(self, *, active_slots=frozenset(), now: float | None = None) -> int:
        with self._transaction() as ready:
            if not ready:
                return 0
            now = self.clock() if now is None else now
            kept = {
                key: r for key, r in self._records.items()
                if r.expires_at > now and r.updated_at <= now
                and verify_persisted_home(self.root, r.slot_id) is not None
            }
            revoked = self._pruned_revoked(now=now)
            if len(kept) != len(self._records) or len(revoked) != len(self._revoked):
                self._commit(kept, revoked=revoked)
            protected = active_slots | {r.slot_id for r in kept.values()}
            return self._clean_slots(protected)
