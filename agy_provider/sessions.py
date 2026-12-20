"""Bounded native process pool; AstrBot history is the source of truth."""

import asyncio
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from weakref import WeakSet
from dataclasses import dataclass, field
from pathlib import Path

from astrbot.api import logger

from .auth import bridge_auth
from .builtin_tools import BuiltinDenied, is_known_builtin, supports_read
from .config import Settings
from .errors import AgyError, classified_error
from .failure_guard import FailureGuard, ProbeLease
from .messages import (
    TRANSIENT_SYSTEM_NOTICE,
    ConversationInput,
    attach_transient_data,
    digest,
    neutralize_slash_commands,
    prompt_blocks,
    tool_continuation_tail,
)
from .models import catalog, select
from .paths import remove_tree_robust, windows_long_path
from .process import (
    LaunchInfo,
    _guardrails,
    _join_owned,
    allocate_home,
    cli_changed,
    configured_binary_identity,
    discover,
    launch_args,
    populate_home,
)
from .session_policy import (
    ReuseDecision,
    SentWindow,
    _UNSET,
    _UPSTREAM_CAPACITY_NOTICE_RE,
    classify_rebuild,
    check_persisted_reuse,
    compare_history,
    decide_reuse,
    match_persisted_binding,
    strip_upstream_capacity_notices,
)
from .session_resume import (
    MAX_HOST_EXPECTED_HASHES,
    MAX_PERSISTED_PER_INSTANCE_FLOOR,
    RESUME_SCHEMA_VERSION,
    RESUME_TTL_SECONDS,
    PersistedSessionRecord,
    ResumeStore,
    SlotLease,
    current_epoch,
    ensure_strict_settings,
    file_sha256,
    is_epoch_rotation_pending,
    is_resume_disabled_for_data_root,
    is_safe_session_id,
    is_sha256_hex,
    pending_epoch_rotations,
    policy_fingerprint,
    scrub_auth_file,
    verify_persisted_home,
)
from .telemetry import TelemetryTracker, TurnMeter
from .tools import ToolBroker, ToolSnapshot, result_text_bytes
from .transport import AcpClient, Event, image_capability
from .turn_runner import (
    _MAX_LATE_TOOL_RESULT_AGE,
    TimedOutTool,
    TurnHooks,
    run_stream_turn,
    tool_events,
)

@dataclass
class Session:
    client: AcpClient | None = None
    broker: ToolBroker | None = None
    tool_hash: str = ""
    allow_builtins: bool = False
    home: Path | None = None
    system_hash: str = ""
    system_structured: bool = False
    had_transient: bool = False
    turn_counter: int = 0
    model: str = ""
    effort: str = ""
    host_expected: list[str] = field(default_factory=list)
    sent_window: SentWindow | None = None
    busy: bool = False
    retire_on_release: bool = False
    used_at: float = field(default_factory=time.monotonic)
    lifecycle: asyncio.Lock = field(default_factory=asyncio.Lock)
    finalization_signal: asyncio.Event | None = None
    timed_out_tool: TimedOutTool | None = None
    cli_identity: tuple | None = None
    temporary: bool = False
    catalog_probe: bool = False
    closing_previous_client: bool = False
    generation: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    last_turn: dict | None = None
    settling_meter: TurnMeter | None = field(default=None, repr=False, compare=False)
    persisted_slot_id: str | None = None
    resume_clean: bool = False
    resume_pending_record: PersistedSessionRecord | None = field(default=None, repr=False)
    persist_on_close: bool = False
    agents_md_hash: str = ""
    cli_version: str = ""
    tier_id: str | None = None
    read_allowed: bool = False
    search_allowed: bool = False
    has_mcp: bool = False
    resume_key: str | None = None
    resume_epoch: str | None = None
    resume_created_at: float | None = None
    _resume_store: ResumeStore | None = field(default=None, repr=False)
    _auth_data_root: Path | None = field(default=None, repr=False)
    slot_lease: SlotLease | None = field(default=None, repr=False)
    auth_generation: int = 0
    persistable: bool = True
    last_discard_wall: float = 0.0

    def clear_checkpoint(self):
        self.resume_clean = self.persist_on_close = False
        self.resume_pending_record = None

    def _save_home(self, record):
        store, home = self._resume_store, self.home
        scrub_auth_file(home)
        if (record.expires_at <= time.time()
                or current_epoch(self._auth_data_root) != record.auth_epoch
                or verify_persisted_home(store.root, record.slot_id) != home
                or file_sha256(home / "workspace" / "AGENTS.md") != record.agents_md_hash
                or not self.persist_on_close or self.resume_pending_record is not record
                or is_epoch_rotation_pending(self._auth_data_root)
                or is_resume_disabled_for_data_root(self._auth_data_root)):
            return False
        store.save(record, protected_slots=store.active_slots)
        return True

    def _destroy_home(self, record, *, slot_id=None, resume_key=None):
        # 即使索引不可访问也优先销毁目录，删除绑定时只处理当前租约。
        try:
            remove_tree_robust(self.home, strict=True)
        finally:
            if record:
                slot_id = slot_id or record.slot_id
                resume_key = resume_key or record.session_key
            if self._resume_store and resume_key and slot_id:
                try:
                    self._resume_store.delete(
                        resume_key, slot_id=slot_id, delete_dir=False,
                        owner=self.slot_lease,
                    )
                except (OSError, ValueError):
                    logger.warning("AGY 恢复索引撤销失败，已放弃恢复。")

    async def _release_home(self):
        slot_id = self.persisted_slot_id
        resume_key = self.resume_key
        record = self.resume_pending_record
        saved = False
        try:
            try:
                if self._resume_store and self.persisted_slot_id and self.persist_on_close and record:
                    saved = await _run_disk(self._save_home, record)
            except Exception:
                logger.warning("AGY 隔离会话清理或保存失败，已放弃恢复。")
            finally:
                # 保存期间登录切换也可撤销记录。
                if not saved or not self.persist_on_close or self.resume_pending_record is not record:
                    self.clear_checkpoint()
                    await _run_disk(
                        self._destroy_home, record, slot_id=slot_id, resume_key=resume_key,
                    )
        finally:
            if self.slot_lease:
                await _run_disk(self.slot_lease.release)
                self.slot_lease = None
        self.persisted_slot_id = self.resume_key = self.resume_epoch = None
        self.resume_created_at = None
        self.last_discard_wall = 0.0
        self._resume_store = self._auth_data_root = None
        self.home = None

    @property
    def expected(self) -> list[str]:
        return self.host_expected

    @expected.setter
    def expected(self, value: list[str]) -> None:
        self.host_expected = list(value)

    def matches_live_context(
        self, request: ConversationInput, model: str, effort: str
    ) -> bool:
        return (
            self.client is not None
            and self.client.alive
            and self.system_hash == request.system_hash
            and self.system_structured == request.system_structured
            and self.model == model
            and self.effort == effort
        )

    async def close(self) -> None:
        async with self.lifecycle:
            await self.close_unlocked()

    async def close_unlocked(self) -> None:
        await _join_owned(asyncio.create_task(self._cleanup()))

    async def _cleanup(self) -> None:
        self.settling_meter = None
        self.last_turn = None
        closed = False
        try:
            try:
                if (self.persist_on_close and self.resume_pending_record and self.home
                        and self.persisted_slot_id and self.client):
                    try:
                        if await self.client.close_session() == "failed":
                            self.clear_checkpoint()
                    except Exception:
                        self.clear_checkpoint()
                        logger.warning("AGY 会话关闭请求失败，已放弃恢复。")
            finally:
                try:
                    if self.broker:
                        await self.broker.close()
                        self.broker = None
                finally:
                    if self.client:
                        await self.client.close()
                        self.client = None
            closed = True
        finally:
            if not closed:
                self.clear_checkpoint()
            if self.home and self.client is None:
                await self._release_home()
            self.clear_checkpoint()
            self.agents_md_hash = self.cli_version = ""
            self.tier_id = None
            self.read_allowed = self.search_allowed = self.has_mcp = False
            self.host_expected.clear()
            self.sent_window = None
            self.system_hash = ""
            self.system_structured = False
            self.had_transient = False
            self.turn_counter = 0
            self.model = ""
            self.effort = ""
            self.tool_hash = ""
            self.finalization_signal = None
            self.timed_out_tool = None
            self.cli_identity = None


BACKGROUND_RUNTIMES = set()


async def _run_disk(fn, *args, **kwargs):
    return await _join_owned(asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs)))


def _preserves_error(exc: BaseException | None) -> bool:
    return exc is not None and (
        not isinstance(exc, Exception)
        or (
            isinstance(exc, AgyError)
            and (
                exc.code in {"AUTH", "POLICY", "REGION", "CLI_CHANGED", "CLOSED"}
                or exc.no_retry
                or exc.no_fallback
            )
        )
    )


def _resume_key(key):
    # 宿主入口已传入摘要，独立调用方传入的其他键也必须脱敏。
    return key if is_sha256_hex(key) else digest(key)


def _policy(settings, allow_builtins, has_mcp, read_allowed, search_allowed):
    guardrails = _guardrails(
        mcp_tools=has_mcp or read_allowed or search_allowed,
        read_allowed=read_allowed, search_allowed=search_allowed, has_mcp=has_mcp,
    )
    return policy_fingerprint(
        settings, allow_builtins=allow_builtins, read_allowed=read_allowed,
        search_allowed=search_allowed, has_mcp=has_mcp, guardrails_hash=digest(guardrails),
    )


class Runtime:
    def __init__(
        self, settings: Settings, root: Path, *, clock=time.monotonic,
        instance_identity: str | None = None, data_root: Path | None = None,
    ):
        self.settings = settings
        self.clock = clock
        self.admin_secret = secrets.token_bytes(32)
        self.root = windows_long_path(root / ("runtime-" + uuid.uuid4().hex))
        self.instance_identity = instance_identity if isinstance(instance_identity, str) and instance_identity else None
        self.auth_data_root = windows_long_path(data_root) if data_root is not None else None
        self.resume_root = windows_long_path(root / "resume")
        self.resume_store = ResumeStore(
            self.resume_root, max_slots=max(settings.max_sessions * 4, MAX_PERSISTED_PER_INSTANCE_FLOOR),
        )
        self._active_resume_slots: set[str] = self.resume_store.active_slots
        self._last_checkpoint_wall: dict[str, float] = {}
        self.auth_generation = 0
        self.resume_disabled_due_to_auth_error = False
        self._maintenance = None
        self._resume_initialized = False
        self.sessions: dict[str, Session] = {}
        self.pool = asyncio.Condition()
        self.retiring: dict[str, tuple[Session, asyncio.Task]] = {}
        # Each cold waiter may claim one retiring slot. None means the close
        # finished and that slot is reserved until admission or cancellation.
        self.reservations: dict[str, str | None] = {}
        self.reservation_owners = {}
        self.active_leases = 0
        self.shutdown: asyncio.Task | None = None
        self.callers = 0
        self.entry_changed = asyncio.Event()
        self.delivered_signals = WeakSet()
        self.stopped = False
        self.info_lock = asyncio.Lock()
        self.model_refresh = None
        self.model_published = None
        self.model_refresh_waiters = 0
        self.model_epoch = 0
        self.model_cache: list[str] = []
        self.model_cache_time = 0.0
        self.model_cache_identity = None
        self.sweeper: asyncio.Task | None = None
        self.turns = {}
        self.entry_locks = {}
        self.tool_outcomes: dict[str, str] = {}
        # Keep timeout attribution even after the pool drops the session or the
        # late result has been consumed. Recovery state lives with the session.
        self.tool_timeouts: dict[str, None] = {}
        self.telemetry = TelemetryTracker(
            cost_log_enabled=settings.cost_log_enabled, clock=clock,
            emit_line=lambda line: logger.info(line),
        )
        self.failure_guard = FailureGuard(clock=clock)

    @property
    def resume_enabled(self) -> bool:
        return bool(self.settings.experimental_session_resume and self.instance_identity
                    and self.auth_data_root is not None and not self.resume_disabled_due_to_auth_error
                    and not is_epoch_rotation_pending(self.auth_data_root)
                    and not is_resume_disabled_for_data_root(self.auth_data_root))

    async def _run_disk(self, fn, *args, **kwargs):
        return await _run_disk(fn, *args, **kwargs)

    async def _maintain_resume(self, purge):
        action = self.resume_store.purge_all if purge else self.resume_store.prune_expired
        try:
            await self._run_disk(action, active_slots=self._active_resume_slots)
        except (OSError, ValueError):
            logger.warning("AGY 恢复目录维护失败，将继续清理活跃会话。")

    @staticmethod
    async def _wait_rotation(task) -> bool:
        if (hasattr(task, "get_loop") and task.get_loop() is asyncio.get_running_loop()
                and not task.done()):
            try:
                await asyncio.shield(task)
            except Exception:
                # 登录服务已记录轮换失败，并按数据目录停用恢复。
                pass
            return True
        return False

    async def initialize_resume(self):
        """在宿主初始化或首次使用时清理旧槽位，等待登录失效任务完成。"""
        while True:
            if self.auth_data_root is not None:
                waited = False
                for rotation in pending_epoch_rotations(self.auth_data_root):
                    waited |= await self._wait_rotation(rotation)
                if waited:
                    continue
            if not self._resume_initialized:
                self._resume_initialized = True
                self._maintenance = asyncio.create_task(
                    self._maintain_resume(not self.settings.experimental_session_resume)
                )
            task = self._maintenance
            if task is None:
                return
            await asyncio.shield(task)
            if task is self._maintenance:
                self._maintenance = None

    def disable_resume_for_process(self):
        self.resume_disabled_due_to_auth_error = True
        for session in [*self.sessions.values(), *(s for s, _ in self.retiring.values())]:
            session.clear_checkpoint()

    def invalidate_auth(self, *, wait_for=None):
        self.auth_generation += 1
        self._last_checkpoint_wall.clear()
        self.invalidate_model_cache()
        for session in [*self.sessions.values(), *(s for s, _ in self.retiring.values())]:
            session.clear_checkpoint()
            session.retire_on_release = True
            if session.client:
                session.client.reusable = False
                session.client.invalidate_auth()
        for key, session in list(self.sessions.items()):
            if not session.busy:
                self._retire(key, session, None if self.stopped else "auth_changed")

        previous = self._maintenance
        retiring = [task for _, task in self.retiring.values()]

        async def purge():
            if wait_for is not None:
                await self._wait_rotation(wait_for)
            if previous:
                await previous
            if retiring:
                await asyncio.gather(*retiring, return_exceptions=True)
            await self._maintain_resume(True)

        self._resume_initialized = True
        self._maintenance = asyncio.create_task(purge())

    def can_try_resume(self, key, tombstone) -> bool:
        return self.resume_enabled and bool(key) and not tombstone

    def mark_resume_dirty(self, session: Session, key: str | None) -> None:
        session.clear_checkpoint()
        if self.resume_enabled and key:
            session.resume_key = _resume_key(key)

    async def discard_persisted(
        self, key: str | None, *, session: Session | None = None,
        slot_id: str | None = None, max_updated_at: float | None = None,
        strict: bool = False,
    ) -> None:
        if session:
            session.clear_checkpoint()
        if self.resume_enabled and key:
            try:
                await self._run_disk(
                    self.resume_store.delete, _resume_key(key),
                    slot_id=slot_id, max_updated_at=max_updated_at,
                    require_revoked=strict,
                )
            except (OSError, ValueError):
                if strict:
                    if session:
                        session.retire_on_release = True
                        if session.client:
                            session.client.reusable = False
                    logger.warning("AGY 恢复检查点撤销失败，已中止本轮发送。")
                    raise AgyError(
                        "CLOSED",
                        "AGY 恢复检查点撤销失败，已中止发送以避免恢复过期状态。",
                        no_retry=True,
                    ) from None
                logger.warning("AGY 恢复索引失效失败，已清除内存检查点。")
            else:
                if strict and session and max_updated_at is not None:
                    session.last_discard_wall = max(session.last_discard_wall, float(max_updated_at))

    def build_resume_record(self, session, key, provider_id) -> PersistedSessionRecord | None:
        if (not self.resume_enabled or not key or not session.persisted_slot_id
                or not session.client or not is_safe_session_id(getattr(session.client, "session_id", None))
                or not session.cli_identity or not session.agents_md_hash
                or not 1 <= len(session.host_expected) <= MAX_HOST_EXPECTED_HASHES):
            return None
        # 关闭时在工作线程重新核对磁盘代次。
        epoch = session.resume_epoch
        if not epoch or session.auth_generation != self.auth_generation:
            return None
        window = session.sent_window or SentWindow()
        if len(window.hashes) > MAX_HOST_EXPECTED_HASHES:
            return None
        now = time.time()
        updated_at = max(now, session.last_discard_wall + 1e-3) if session.last_discard_wall else now
        created_at = min(session.resume_created_at or updated_at, updated_at)
        record = PersistedSessionRecord(
            schema_version=RESUME_SCHEMA_VERSION, slot_id=session.persisted_slot_id,
            acp_session_id=session.client.session_id, session_key=_resume_key(key),
            provider_id_hash=digest(provider_id), instance_identity=self.instance_identity,
            auth_epoch=epoch, auth_bridge=self.settings.auth_bridge,
            cli_identity=list(session.cli_identity), cli_version=session.cli_version,
            tier_id=session.tier_id, policy_fingerprint=_policy(
                self.settings, session.allow_builtins, session.has_mcp, session.read_allowed,
                session.search_allowed,
            ),
            system_hash=session.system_hash, system_structured=session.system_structured,
            agents_md_hash=session.agents_md_hash, model=session.model, effort=session.effort,
            tool_hash=session.tool_hash, allow_builtins=session.allow_builtins,
            read_allowed=session.read_allowed, search_allowed=session.search_allowed,
            has_mcp=session.has_mcp, had_transient=session.had_transient,
            turn_counter=session.turn_counter, host_expected=list(session.host_expected),
            sent_window_hashes=list(window.hashes), sent_window_omitted=window.omitted_messages,
            sent_window_hash=window.window_hash, created_at=created_at,
            updated_at=updated_at, expires_at=updated_at + RESUME_TTL_SECONDS,
        )
        return PersistedSessionRecord.from_dict(record.to_dict())

    def last_checkpoint_wall(self, key: str | None) -> float:
        if not key:
            return 0.0
        return self._last_checkpoint_wall.get(_resume_key(key), 0.0)

    def checkpoint_resumable(self, session, key, provider_id) -> None:
        session.clear_checkpoint()
        if (not self.resume_enabled or not session.persistable or session.temporary or session.retire_on_release
                or session.timed_out_tool is not None or session.finalization_signal is not None
                or (session.broker and (session.broker.delivery_uncertain
                                        or getattr(session.broker, "pending", None)
                                        or session.broker.ledger_near_limit()))):
            return
        try:
            record = self.build_resume_record(session, key, provider_id)
        except OSError:
            logger.warning("AGY 认证代次不可用，已放弃保存会话。")
            return
        if record:
            session.resume_pending_record = record
            session.resume_clean = True
            session.resume_created_at = record.created_at
            prev = self._last_checkpoint_wall.pop(record.session_key, 0.0)
            self._last_checkpoint_wall[record.session_key] = max(prev, record.updated_at)
            limit = max(64, self.settings.max_sessions * 4)
            while len(self._last_checkpoint_wall) > limit:
                del self._last_checkpoint_wall[next(iter(self._last_checkpoint_wall))]

    @contextmanager
    def waiting(self):
        if self.callers >= self.settings.max_pending:
            raise AgyError("BUSY", "AGY 等待队列已满，请稍后再试。")
        self.callers += 1
        try:
            yield
        finally:
            self.callers -= 1

    def notify_entries(self):
        self.entry_changed.set()
        self.entry_changed = asyncio.Event()

    def release_entry(self, key, owner):
        if self.entry_locks.get(key) is owner:
            del self.entry_locks[key]
            self.notify_entries()

    async def acquire_entry(self, key, signal, wait):
        while True:
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用或重新加载。")
            turn = self.turns.get(key)
            if key not in self.entry_locks and (turn is None or turn.signal is signal):
                owner = self.entry_locks[key] = object()
                return owner
            with self.waiting():
                changed = turn.done_event if turn is not None and turn.signal is not signal else self.entry_changed
                await wait(changed.wait(), signal)

    def pool_stats(self) -> dict[str, int]:
        owned = [*self.sessions.values(), *(s for s, _ in self.retiring.values())]
        live_processes = 0
        for session in owned:
            client = session.client
            if client is not None:
                proc = getattr(client, "proc", None)
                live_processes += (proc.returncode is None if proc is not None else client.alive)
        return {
            "active_sessions": len(owned),
            "max_sessions": self.settings.max_sessions,
            "live_processes": live_processes,
            "active_tool_turns": len(self.turns),
            "waiting_callers": self.callers,
            "active_requests": self.active_leases,
            "max_concurrent": self.settings.max_concurrent,
            "max_pending": self.settings.max_pending,
            "queue_timeout": self.settings.queue_timeout,
        }

    def record_tool_outcome(self, call_id, state):
        self.tool_outcomes[call_id] = state
        while len(self.tool_outcomes) > 256:
            del self.tool_outcomes[next(iter(self.tool_outcomes))]

    async def launch_info(self) -> LaunchInfo:
        async with self.info_lock:
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用或重新加载。")
            return await discover(self.settings)

    def _retire(self, key: str, session: Session, reason: str | None = None) -> asyncio.Task:
        """在池锁内交接会话，只有正常回收或停机可提交干净记录。"""
        slot_id = session.persisted_slot_id or (
            session.resume_pending_record.slot_id if session.resume_pending_record else None
        )
        session.persist_on_close = bool(
            self.resume_enabled and session.resume_clean and session.resume_pending_record is not None
            and not session.busy and session.persistable and not session.temporary and not session.retire_on_release
            and session.timed_out_tool is None and session.finalization_signal is None
            and session.client is not None and session.client.alive
            and getattr(session.client, "reusable", True)
            and (reason in {"idle_expired", "pool_evicted"} or (self.stopped and reason is None))
        )
        discard = not session.persist_on_close
        if discard:
            session.clear_checkpoint()

        async def close():
            try:
                try:
                    await session.close()
                finally:
                    if discard and session.persistable and slot_id:
                        await self.discard_persisted(key, session=session, slot_id=slot_id)
            except BaseException:
                async with self.pool:
                    for target, victim in list(self.reservations.items()):
                        if victim == key:
                            del self.reservations[target]
                            self.reservation_owners.pop(target, None)
                    self.pool.notify_all()
                # Keep the slot and path for a later sweep or shutdown retry.
                logger.error("AGY 会话回收失败，将重试。")
                raise
            async with self.pool:
                del self.retiring[key]
                self._unregister_idle_runtime()
                for target, victim in self.reservations.items():
                    if victim == key:
                        self.reservations[target] = None
                        break
                self.pool.notify_all()

        BACKGROUND_RUNTIMES.add(self)
        self.sessions.pop(key, None)
        task = asyncio.create_task(close(), name="agy:retire-session")
        self.retiring[key] = (session, task)
        # An eviction can outlive the requesting waiter.
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        if reason:
            # 干净挂起也计入淘汰统计，但不留下阻止后续恢复的标记。
            self.telemetry.record_eviction(None if session.persist_on_close else key, reason)
        return task

    def _claim_retiring_slot(self, key: str) -> bool:
        claimed = self.reservations.values()
        for retiring_key, (_, closer) in self.retiring.items():
            if retiring_key not in claimed and not closer.done():
                self.reservations[key] = retiring_key
                return True
        # 探测会在握手后主动释放槽位，即使最后一个查询者取消也要等到清理完成。
        # 仍在退役的探测可能已被另一名等待者预订，不能借此提前淘汰聊天。
        if (any(s.catalog_probe for s in self.sessions.values())
                or any(s.catalog_probe and not closer.done() for s, closer in self.retiring.values())):
            return False
        idle = ((k, s) for k, s in self.sessions.items() if not s.busy)
        victim = min(idle, key=lambda pair: pair[1].used_at, default=None)
        if victim is None:
            return False
        old_key, session = victim
        self._retire(old_key, session, "pool_evicted")
        self.reservations[key] = old_key
        return True

    def ensure_sweeper(self):
        if self.sweeper is None and not self.stopped:
            BACKGROUND_RUNTIMES.add(self)
            self.sweeper = asyncio.create_task(self._sweep(), name="agy:idle-reaper")

    async def _reserve(
        self, key: str, deadline: float, temporary=False, *, allow_eviction: bool = True,
    ) -> Session:
        owner = object()
        async with self.pool:
            try:
                while True:
                    if self.stopped:
                        raise AgyError("CLOSED", "插件已停用或重新加载。")
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError
                    claimed = self.reservation_owners.get(key) is owner
                    saturated = self.active_leases >= self.settings.max_concurrent
                    session = self.sessions.get(key)
                    if (saturated or key in self.retiring or (not claimed and key in self.reservations)):
                        with self.waiting():
                            # 只有探测占满并发槽时才让出，聊天仍须等待原租约正常释放。
                            if (saturated and allow_eviction and (session is None or not session.busy)
                                    and any(s.catalog_probe for s in self.sessions.values())):
                                self._cancel_model_refresh()
                            await self.pool.wait()
                        continue
                    if session is None:
                        held = len(self.sessions) + len(self.retiring)
                        held += sum(victim is None for victim in self.reservations.values())
                        slot_ready = claimed and self.reservations[key] is None
                        if slot_ready or held < self.settings.max_sessions:
                            session = self.sessions[key] = Session(used_at=self.clock())
                        elif not allow_eviction:
                            raise AgyError("BUSY", "AGY 会话池已满，暂时无法刷新模型目录，请稍后再试。")
                        elif not claimed:
                            if self.callers < self.settings.max_pending and self._claim_retiring_slot(key):
                                self.reservation_owners[key] = owner
                    if session is not None and not session.busy:
                        if not temporary:
                            self.ensure_sweeper()
                        self.active_leases += 1
                        session.busy = True
                        return session
                    with self.waiting():
                        await self.pool.wait()
            finally:
                if self.reservation_owners.get(key) is owner:
                    del self.reservation_owners[key]
                    del self.reservations[key]
                    self.pool.notify_all()

    async def _release(self, key: str, session: Session, temporary: bool) -> None:
        async with self.pool:
            self.active_leases -= 1
            session.busy = False
            session.used_at = self.clock()
            cleanup = None
            if self.sessions.get(key) is session:
                dead = session.client is not None and not session.client.alive
                if temporary or self.stopped or session.retire_on_release or session.client is None or dead:
                    reason = ("process_dead" if dead and not temporary and not self.stopped
                              and self.telemetry.peek_tombstone(key) is None else None)
                    cleanup = self._retire(key, session, reason)
            elif key in self.retiring and self.retiring[key][0] is session:
                cleanup = self.retiring[key][1]
            self.pool.notify_all()
        if cleanup:
            await cleanup

    @asynccontextmanager
    async def lease(
        self, key: str, temporary: bool, *, deadline: float | None = None,
        allow_eviction: bool = True,
    ):
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用或重新加载。")
        await self.initialize_resume()
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + self.settings.queue_timeout
        try:
            async with asyncio.timeout_at(deadline):
                if allow_eviction:
                    session = await self._reserve(key, deadline, temporary)
                else:
                    session = await self._reserve(key, deadline, temporary, allow_eviction=False)
                # 获得租约后、首次让出事件循环前标记，目录探测和匿名请求均不可管理。
                session.temporary = temporary
        except TimeoutError:
            raise AgyError("BUSY", "等待 AGY 会话超时，请稍后再试。") from None
        body_exc: BaseException | None = None
        try:
            yield session
        except BaseException as exc:
            body_exc = exc
            session.clear_checkpoint()
            raise
        finally:
            pending_record = session.resume_pending_record
            slot_id = session.persisted_slot_id or (
                pending_record.slot_id if pending_record else None
            )
            slot_updated_at = pending_record.updated_at if pending_record else None
            release_task = asyncio.create_task(self._release(key, session, temporary))
            cancelled = None
            while not release_task.done():
                try:
                    await asyncio.shield(release_task)
                except asyncio.CancelledError as exc:
                    # 先阻止并发退役保存，再等待租约和目录清理完成。
                    session.clear_checkpoint()
                    cancelled = exc
                except Exception:
                    break
            try:
                release_task.result()
            except Exception:
                if body_exc is not None or cancelled is not None:
                    logger.warning("AGY 租约释放清理失败，已保留原始异常。")
                else:
                    raise
            finally:
                if cancelled is not None:
                    session.clear_checkpoint()
                    if slot_id and session.persistable:
                        await self.discard_persisted(
                            key, session=session, slot_id=slot_id, max_updated_at=slot_updated_at,
                        )
                    raise cancelled

    async def open(
        self,
        session: Session,
        system: str,
        snapshot=None,
        *,
        allow_builtins: bool = False,
    ) -> dict:
        async with session.lifecycle:
            return await self._open_unlocked(
                session, system, snapshot, allow_builtins=allow_builtins
            )

    async def _open_unlocked(
        self,
        session: Session,
        system: str,
        snapshot=None,
        *,
        allow_builtins: bool = False,
    ) -> dict:
        start_epoch = self.model_epoch
        session.auth_generation = self.auth_generation
        # 先使旧句柄和本代结算失效，再等待旧 client 清理。
        session.generation = secrets.token_hex(16)
        session.settling_meter = None
        session.last_turn = None
        session.turn_counter = 0
        session.model = ""
        session.closing_previous_client = True
        try:
            await session.close_unlocked()
        finally:
            session.closing_previous_client = False
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用。")
        if session.retire_on_release or session.auth_generation != self.auth_generation:
            raise AgyError("AUTH", "登录状态已变化，会话启动已中止。", no_retry=True)
        info = await self.launch_info()
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用。")
        if session.retire_on_release or session.auth_generation != self.auth_generation:
            raise AgyError("AUTH", "登录状态已变化，会话启动已中止。", no_retry=True)
        flags = self._tool_flags(info, snapshot, allow_builtins)
        has_mcp, read_allowed, search_allowed = flags
        tools_mode = any(flags)

        def create_home():
            if session.home is None:
                session.home = allocate_home(self.root, canonical=tools_mode and read_allowed)
            populate_home(
                session.home, system, tools_mode=tools_mode, settings=self.settings,
                read_allowed=read_allowed, search_allowed=search_allowed, has_mcp=has_mcp,
            )
            if session.persisted_slot_id:
                session.agents_md_hash = file_sha256(session.home / "workspace" / "AGENTS.md") or ""

        async def allocate():
            epoch = await self._run_disk(current_epoch, self.auth_data_root)
            slot, home, lease = await self._run_disk(self.resume_store.allocate_slot)
            self._own_slot(session, slot, home, epoch, lease)

        try:
            if self.resume_enabled and session.persistable and not session.temporary:
                await _join_owned(asyncio.create_task(allocate()))
            await self._run_disk(create_home)
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用。")
            if session.retire_on_release or session.auth_generation != self.auth_generation:
                raise AgyError("AUTH", "登录状态已变化，会话启动已中止。", no_retry=True)
            result = await self._start_session(session, info, snapshot, allow_builtins, flags)
            if not session.temporary and info.identity is not None and start_epoch == self.model_epoch:
                self._remember_models(catalog(result), info.identity)
            return result
        except BaseException:
            session.retire_on_release = True
            try:
                await session.close_unlocked()
            except Exception:
                logger.warning("AGY 会话启动失败后清理异常，将保留原始错误。")
            raise

    def _own_slot(self, session, slot, home, epoch, lease):
        session.slot_lease = lease
        session._resume_store = self.resume_store
        session._auth_data_root = self.auth_data_root
        session.persisted_slot_id = slot
        session.home = home
        session.resume_epoch = epoch

    def _tool_flags(self, info, snapshot, allow_builtins):
        has_mcp = bool(snapshot and snapshot.tools)
        read_allowed = bool(
            allow_builtins
            and self.settings.enable_tools
            and self.settings.builtin_read_file == "allow_once"
            and supports_read(info.version)
        )
        search_allowed = bool(
            allow_builtins
            and self.settings.enable_tools
            and self.settings.builtin_search_web == "allow"
        )
        return has_mcp, read_allowed, search_allowed

    def _check_launch(self, info):
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用。")
        if info.identity is not None and configured_binary_identity(self.settings) != info.identity:
            raise cli_changed()

    async def _start_session(self, session, info, snapshot, allow_builtins, flags, record=None):
        """新建和恢复共用启动与权限边界，绝不接续旧桥或旧账本。"""
        self._check_launch(info)
        has_mcp, read_allowed, search_allowed = flags
        workspace = session.home / "workspace"
        client = session.client = AcpClient(self.settings)
        await client.start(
            launch_args(info, session.home, customizations_mode=self.settings.agy_customizations_mode),
            workspace,
        )
        self._check_launch(info)
        if session.retire_on_release or session.auth_generation != self.auth_generation:
            raise AgyError("AUTH", "登录状态已变化，会话启动已中止。", no_retry=True)
        if record and not client.supports_resume:
            raise AgyError("UNSUPPORTED", "当前 CLI 未声明会话恢复能力。")
        servers = []
        if any(flags):
            broker = session.broker = ToolBroker(snapshot or ToolSnapshot(None), self.settings)
            if read_allowed and client.verified_read:
                broker.read_workspace = workspace
            broker.client = client
            broker.audit_sink = self.record_tool_outcome
            if has_mcp:
                servers = [await broker.start()]
            client.tool_broker = broker
        if record:
            epoch = await self._run_disk(current_epoch, self.auth_data_root)
            if session.retire_on_release or epoch != record.auth_epoch:
                raise AgyError("AUTH", "登录状态已变化，会话恢复已中止。", no_retry=True)
            result = await client.resume_session(record.acp_session_id, workspace, servers)
        else:
            result = await client.new_session(workspace, servers)
        self._check_launch(info)
        if session.retire_on_release or session.auth_generation != self.auth_generation:
            raise AgyError("AUTH", "登录状态已变化，会话启动已中止。", no_retry=True)
        session.cli_identity = info.identity
        session.cli_version = info.version
        session.tier_id = getattr(client, "session_tier_id", None)
        if record and record.tier_id != session.tier_id:
            raise AgyError("PROTOCOL", "恢复回执的订阅档位已变化。")
        if session.broker:
            session.broker.session_id = client.session_id
        session.tool_hash = snapshot.fingerprint if has_mcp else ""
        session.allow_builtins = bool(allow_builtins)
        session.has_mcp, session.read_allowed, session.search_allowed = flags
        return result

    async def try_resume(
        self, session, key, provider_id, request, model, effort, snapshot, *,
        allow_builtins, tombstone, select_fn,
    ):
        if not self.can_try_resume(key, tombstone) or session.temporary or not session.persistable:
            return None
        await self.initialize_resume()
        if not self.resume_enabled:
            return None
        binding = _resume_key(key)

        async def consume():
            # 取消也要等消费事务交回租约，再由统一清理路径释放。
            consumed = await self._run_disk(self.resume_store.consume, binding)
            if consumed is None:
                return None
            record, lease = consumed
            self._own_slot(session, record.slot_id, self.resume_root / record.slot_id,
                           record.auth_epoch, lease)
            session.resume_key = binding
            return record

        async with session.lifecycle:
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用。")
            if session.client is not None:
                return None
            start_epoch = self.model_epoch
            session.auth_generation = self.auth_generation
            try:
                record = await _join_owned(asyncio.create_task(consume()))
                if not record:
                    return None
                info = await self.launch_info()
                home = await self._run_disk(verify_persisted_home, self.resume_root, record.slot_id)
                flags = self._tool_flags(info, snapshot, allow_builtins)
                epoch = await self._run_disk(current_epoch, self.auth_data_root)
                agents_hash = (
                    await self._run_disk(file_sha256, home / "workspace" / "AGENTS.md")
                    if home else None
                )
                mismatch = match_persisted_binding(
                    record, expected_provider_hash=digest(provider_id),
                    expected_instance_identity=self.instance_identity, expected_session_key=binding,
                    expected_auth_epoch=epoch, expected_auth_bridge=self.settings.auth_bridge,
                    expected_cli_identity=info.identity, expected_cli_version=info.version,
                    expected_policy_fingerprint=_policy(self.settings, allow_builtins, *flags),
                    expected_agents_md_hash=agents_hash, now=time.time(),
                )
                if (mismatch or not home or start_epoch != self.model_epoch
                        or flags != (record.has_mcp, record.read_allowed, record.search_allowed)):
                    await session.close_unlocked()
                    return None
                decision = check_persisted_reuse(
                    record, request, model, effort, snapshot,
                    allow_builtins=allow_builtins, tombstone=tombstone,
                )
                if not decision.reuse:
                    await session.close_unlocked()
                    return None
                await self._run_disk(scrub_auth_file, home)
                await self._run_disk(ensure_strict_settings, home)
                if self.settings.auth_bridge:
                    await self._run_disk(bridge_auth, home)
                if await self._run_disk(verify_persisted_home, self.resume_root, record.slot_id) != home:
                    raise OSError("恢复目录已失效。")
                result = await self._start_session(
                    session, info, snapshot, allow_builtins, flags, record,
                )
                await select_fn(
                    session.client, result, model, effort, fallback_effort=self.settings.thought_level,
                )
                self._check_launch(info)
                epoch = await self._run_disk(current_epoch, self.auth_data_root)
                if start_epoch != self.model_epoch or epoch != record.auth_epoch:
                    raise AgyError("AUTH", "登录状态已变化，会话恢复已中止。", no_retry=True)
                session.system_hash = record.system_hash
                session.system_structured = record.system_structured
                session.agents_md_hash = record.agents_md_hash
                session.model, session.effort = model, effort
                session.had_transient = record.had_transient
                session.turn_counter = record.turn_counter
                session.host_expected = list(record.host_expected)
                session.sent_window = SentWindow(
                    list(record.sent_window_hashes), record.sent_window_omitted, record.sent_window_hash,
                )
                session.resume_created_at = record.created_at
                self._remember_models(catalog(result), info.identity)
                return decision, result
            except BaseException as exc:
                should_reraise = _preserves_error(exc)
                if should_reraise:
                    session.retire_on_release = True
                try:
                    await session.close_unlocked()
                except Exception:
                    logger.warning("AGY 会话恢复失败后清理异常，将保留原始错误。")
                if should_reraise:
                    raise
                logger.warning("AGY 跨重启会话恢复失败，将回退冷重建。")
                return None

    def invalidate_model_cache(self):
        self.model_epoch += 1
        # A new login must not join a refresh already signalled for the previous one.
        self._cancel_model_refresh()
        self.model_cache.clear()
        self.model_cache_time = 0.0
        self.model_cache_identity = None

    def _remember_models(self, models: list[str], identity: tuple) -> None:
        self.model_cache = models
        self.model_cache_identity = identity
        self.model_cache_time = time.monotonic()
        if self.model_published is not None and not self.model_published.done():
            self.model_published.set_result(None)

    def _cached_models(self) -> list[str] | None:
        if not self.model_cache:
            return None
        if (self.model_cache_identity is None
                or configured_binary_identity(self.settings) != self.model_cache_identity
                or time.monotonic() - self.model_cache_time >= 300):
            self.model_cache = []
            self.model_cache_identity = None
            return None
        return list(self.model_cache)

    def _cancel_model_refresh(self):
        task = self.model_refresh
        if task is not None and not task.done() and not task.cancelling():
            task.cancel()

    async def get_models(self) -> list[str]:
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用。")
        if cached := self._cached_models():
            return cached
        epoch = self.model_epoch
        if self.model_refresh is None:
            BACKGROUND_RUNTIMES.add(self)
            self.model_published = asyncio.get_running_loop().create_future()
            self.model_refresh = asyncio.create_task(self._refresh_models(epoch))
            self.model_refresh.add_done_callback(self._models_done)
        refresh_task = self.model_refresh
        if refresh_task.cancelling():
            raise AgyError("BUSY", "模型目录探测正在结束，请稍后重试。")
        self.model_refresh_waiters += 1
        try:
            # 排队截止时间由共享 lease 管理。聊天握手先给出目录时无需再等正文或探测收尾。
            # wait 不向共享任务传播调用者取消，也无需另建、回收每个查询者的等待任务。
            await asyncio.wait((refresh_task, self.model_published), return_when=asyncio.FIRST_COMPLETED)
            if self.stopped:
                if refresh_task.cancelled():
                    raise asyncio.CancelledError
                raise AgyError("CLOSED", "插件已停用。")
            if epoch != self.model_epoch:
                raise AgyError("MODEL", "登录状态已变化，请重新获取模型目录。")
            if cached := self._cached_models():
                return cached
            if not refresh_task.done():
                # 目录已发布，但唤醒查询者前 CLI 身份变化。
                raise cli_changed()
            if refresh_task.cancelled():
                raise AgyError("BUSY", "模型目录探测已让出并发槽，请稍后重试。")
            models, result_identity, result_epoch = refresh_task.result()
            if result_epoch != self.model_epoch:
                raise AgyError("MODEL", "登录状态已变化，请重新获取模型目录。")
            if result_identity is not None and result_identity != configured_binary_identity(self.settings):
                raise cli_changed()
            return list(models)
        finally:
            # 完成回调可能已经清空本轮计数，不能影响下一轮刷新。
            if self.model_refresh is refresh_task:
                self.model_refresh_waiters -= 1
                if not self.model_refresh_waiters:
                    self._cancel_model_refresh()

    def _models_done(self, task):
        if not task.cancelled():
            task.exception()
        if self.model_refresh is task:
            self.model_refresh = None
            self.model_published = None
            self.model_refresh_waiters = 0
        self._unregister_idle_runtime()

    def _unregister_idle_runtime(self):
        if self.sweeper is None and not self.retiring and self.model_refresh is None:
            BACKGROUND_RUNTIMES.discard(self)

    async def _refresh_models(self, start_epoch: int):
        async with self.lease(uuid.uuid4().hex, temporary=True, allow_eviction=False) as session:
            session.catalog_probe = True
            if start_epoch != self.model_epoch:
                raise AgyError("MODEL", "登录状态已变化，请重新获取模型目录。")
            if cached := self._cached_models():
                return cached, self.model_cache_identity, start_epoch
            result = await self.open(session, "")
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用。")
            if start_epoch != self.model_epoch:
                raise AgyError("MODEL", "登录状态已变化，请重新获取模型目录。")
            models = catalog(result)
            identity = session.cli_identity
        if identity is not None and identity != configured_binary_identity(self.settings):
            raise cli_changed()
        if start_epoch != self.model_epoch:
            raise AgyError("MODEL", "登录状态已变化，请重新获取模型目录。")
        if identity is not None:
            self._remember_models(models, identity)
        return models, identity, start_epoch

    def stream(
        self,
        request: ConversationInput,
        key: str | None,
        model: str,
        effort: str,
        snapshot: ToolSnapshot | None = None,
        *,
        persistable: bool = True,
        meter: TurnMeter | None = None,
        provider_id: str = "",
        logical_request_id: str | None = None,
        request_fingerprint: str | None = None,
        continuation: bool = False,
        claimed_half_open: ProbeLease | None = None,
        allow_builtins: bool = False,
        host_signal: asyncio.Event | None = None,
        finalizing: bool = False,
        late_tool_result: bool = False,
        queue_deadline: float | None = None,
    ) -> AsyncIterator[Event]:
        return run_stream_turn(
            self, request, key, model, effort, snapshot,
            hooks=lambda: TurnHooks(
                select=select,
                tool_events=tool_events,
                result_text_bytes=result_text_bytes,
                monotonic=time.monotonic,
                warn=logger.warning,
            ),
            persistable=persistable,
            meter=meter,
            provider_id=provider_id,
            logical_request_id=logical_request_id,
            request_fingerprint=request_fingerprint,
            continuation=continuation,
            claimed_half_open=claimed_half_open,
            allow_builtins=allow_builtins,
            host_signal=host_signal,
            finalizing=finalizing,
            late_tool_result=late_tool_result,
            queue_deadline=queue_deadline,
        )

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(min(30, self.settings.idle_ttl))
            if self.resume_enabled:
                await self._maintain_resume(False)
            async with self.pool:
                now = self.clock()
                for key, (session, task) in list(self.retiring.items()):
                    if task.done():
                        self._retire(key, session)
                for key, session in list(self.sessions.items()):
                    if not session.busy and now - session.used_at >= self.settings.idle_ttl:
                        self._retire(key, session, "idle_expired")

    async def close(self) -> None:
        self.stopped = True
        self.notify_entries()
        if self.shutdown is not None and self.shutdown.done():
            if self.shutdown.cancelled() or self.shutdown.exception() is not None:
                self.shutdown = None
        if self.shutdown is None:
            self.shutdown = asyncio.create_task(self._shutdown(), name="agy:runtime-close")
        await _join_owned(self.shutdown)

    async def _shutdown(self) -> None:
        await self.initialize_resume()
        async with self.pool:
            self.pool.notify_all()
        if self.model_refresh:
            self._cancel_model_refresh()
            await asyncio.gather(self.model_refresh, return_exceptions=True)
        if self.sweeper:
            self.sweeper.cancel()
            await asyncio.gather(self.sweeper, return_exceptions=True)
        turns = list(self.turns.values())
        turn_results = await asyncio.gather(*(turn.close() for turn in turns), return_exceptions=True)
        self.turns.clear()
        async with self.pool:
            for key, (session, task) in list(self.retiring.items()):
                if task.done():
                    self._retire(key, session)
            for key, session in list(self.sessions.items()):
                self._retire(key, session)
            pending = list(self.retiring.items())
        results = await asyncio.gather(*(task for _, (_, task) in pending), return_exceptions=True)
        # 关闭期间首次失败的退役清理（如手动重建任务在 sweeper 取消后才抛错）做一次有界重试。
        retried = {}
        async with self.pool:
            for key, (session, task) in list(self.retiring.items()):
                if task.done():
                    retried[key] = self._retire(key, session)
        retry_results = (
            await asyncio.gather(*retried.values(), return_exceptions=True)
            if retried else ()
        )
        remaining_errors = [
            result for (key, _), result in zip(pending, results)
            if isinstance(result, BaseException) and key not in retried
        ]
        for result in (*turn_results, *remaining_errors, *retry_results):
            if isinstance(result, BaseException):
                raise result
        BACKGROUND_RUNTIMES.discard(self)
        try:
            self.root.rmdir()
        except OSError:
            pass
