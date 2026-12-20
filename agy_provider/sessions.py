"""Bounded native process pool; AstrBot history is the source of truth."""

import asyncio
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager, suppress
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
    current_epoch,
    file_sha256,
    is_safe_session_id,
    is_sha256_hex,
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
    _active_slots: set[str] | None = field(default=None, repr=False)

    def clear_checkpoint(self):
        self.resume_clean = self.persist_on_close = False
        self.resume_pending_record = None

    async def _release_home(self):
        store, slot, home = self._resume_store, self.persisted_slot_id, self.home
        if not store or not slot:
            await asyncio.to_thread(remove_tree_robust, home, strict=True)
            self.home = None
            return

        saved = False
        if self.persist_on_close and self.resume_pending_record:
            try:
                await asyncio.to_thread(scrub_auth_file, home)
                # 清理期间登录切换或轮次中止都可撤销待写记录。
                record = self.resume_pending_record
                if (self.persist_on_close and record and record.expires_at > time.time()
                        and current_epoch(self._auth_data_root) == record.auth_epoch
                        and verify_persisted_home(store.root, slot) == home
                        and file_sha256(home / "workspace" / "AGENTS.md") == record.agents_md_hash):
                    store.save(record, protected_slots=self._active_slots)
                    saved = True
            except Exception:
                logger.warning("AGY 隔离会话清理或保存失败，已放弃恢复。")
        if not saved:
            try:
                await asyncio.to_thread(store.delete, self.resume_key, slot_id=slot)
            except OSError:
                # 索引写入失败也不能把含认证路径的目录遗留在磁盘。
                await asyncio.to_thread(store.delete_slot_dir, slot)
                raise
        self._active_slots.discard(slot)
        self.persisted_slot_id = self.resume_key = self.resume_epoch = None
        self.resume_created_at = None
        self._resume_store = self._active_slots = None
        self._auth_data_root = None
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
            if (self.persist_on_close and self.resume_pending_record and self.home
                    and self.persisted_slot_id and self.client):
                with suppress(Exception):
                    await self.client.close_session()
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


def _resume_key(key):
    # 宿主入口已传入摘要，独立调用方传入的其他键也必须脱敏。
    return key if is_sha256_hex(key) else digest(key)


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
        if not settings.experimental_session_resume:
            self.resume_store.purge_all(active_slots=self._active_resume_slots)
        elif self.resume_root.exists():
            self.resume_store.prune_expired(active_slots=self._active_resume_slots)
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
                    and self.auth_data_root is not None)

    def invalidate_auth(self):
        self.invalidate_model_cache()
        for session in [*self.sessions.values(), *(s for s, _ in self.retiring.values())]:
            session.clear_checkpoint()
            if session.persisted_slot_id:
                session.retire_on_release = True
                if session.client:
                    session.client.reusable = False
        self.resume_store.purge_all(active_slots=self._active_resume_slots)
        for key, session in list(self.sessions.items()):
            if session.persisted_slot_id and not session.busy:
                self._retire(key, session, "auth_changed")

    def can_try_resume(self, key, tombstone) -> bool:
        return self.resume_enabled and bool(key) and not tombstone

    def mark_resume_dirty(self, session: Session, key: str | None) -> None:
        session.clear_checkpoint()
        if self.resume_enabled and key:
            session.resume_key = _resume_key(key)
            self.discard_persisted(key, session=session)

    def discard_persisted(self, key: str | None, *, session: Session | None = None) -> None:
        if session:
            session.clear_checkpoint()
        if self.resume_enabled and key:
            binding = _resume_key(key)
            record = self.resume_store.get(binding)
            if record:
                owned = session and session.home and session.persisted_slot_id == record.slot_id
                self.resume_store.delete(binding, delete_dir=not owned, slot_id=record.slot_id)

    def build_resume_record(self, session, key, provider_id) -> PersistedSessionRecord | None:
        if (not self.resume_enabled or not key or not session.persisted_slot_id
                or not session.client or not is_safe_session_id(getattr(session.client, "session_id", None))
                or not session.cli_identity or not session.agents_md_hash
                or not 1 <= len(session.host_expected) <= MAX_HOST_EXPECTED_HASHES):
            return None
        epoch = current_epoch(self.auth_data_root)
        if session.resume_epoch and session.resume_epoch != epoch:
            return None
        window = session.sent_window or SentWindow()
        if len(window.hashes) > MAX_HOST_EXPECTED_HASHES:
            return None
        now = time.time()
        record = PersistedSessionRecord(
            schema_version=RESUME_SCHEMA_VERSION, slot_id=session.persisted_slot_id,
            acp_session_id=session.client.session_id, session_key=_resume_key(key),
            provider_id_hash=digest(provider_id), instance_identity=self.instance_identity,
            auth_epoch=epoch, auth_bridge=self.settings.auth_bridge,
            cli_identity=list(session.cli_identity), cli_version=session.cli_version,
            tier_id=session.tier_id, policy_fingerprint=policy_fingerprint(
                self.settings, allow_builtins=session.allow_builtins, read_allowed=session.read_allowed,
                search_allowed=session.search_allowed, has_mcp=session.has_mcp,
            ),
            system_hash=session.system_hash, system_structured=session.system_structured,
            agents_md_hash=session.agents_md_hash, model=session.model, effort=session.effort,
            tool_hash=session.tool_hash, allow_builtins=session.allow_builtins,
            read_allowed=session.read_allowed, search_allowed=session.search_allowed,
            has_mcp=session.has_mcp, had_transient=session.had_transient,
            turn_counter=session.turn_counter, host_expected=list(session.host_expected),
            sent_window_hashes=list(window.hashes), sent_window_omitted=window.omitted_messages,
            sent_window_hash=window.window_hash, created_at=session.resume_created_at or now,
            updated_at=now, expires_at=now + RESUME_TTL_SECONDS,
        )
        return PersistedSessionRecord.from_dict(record.to_dict())

    def checkpoint_resumable(self, session, key, provider_id) -> None:
        session.clear_checkpoint()
        if (not self.resume_enabled or session.temporary or session.retire_on_release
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
        session.persist_on_close = bool(
            self.resume_enabled and session.resume_clean and session.resume_pending_record is not None
            and not session.temporary and not session.retire_on_release
            and session.timed_out_tool is None and session.finalization_signal is None
            and session.client is not None and session.client.alive
            and getattr(session.client, "reusable", True)
            and (reason in {"idle_expired", "pool_evicted"} or (self.stopped and reason is None))
        )
        if not session.persist_on_close:
            self.discard_persisted(key, session=session)

        async def close():
            try:
                await session.close()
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
        try:
            yield session
        finally:
            await _join_owned(asyncio.create_task(self._release(key, session, temporary)))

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
        # 先使旧句柄和本代结算失效，再等待旧 client 清理。
        session.generation = secrets.token_hex(16)
        session.settling_meter = None
        session.last_turn = None
        session.turn_counter = 0
        session.model = ""
        session.closing_previous_client = True
        await session.close_unlocked()
        session.closing_previous_client = False
        info = await self.launch_info()
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用。")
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

        try:
            if self.resume_enabled and not session.temporary:
                epoch = current_epoch(self.auth_data_root)
                slot, home = self.resume_store.allocate_slot()
                self._own_slot(session, slot, home, epoch)
            await _join_owned(asyncio.create_task(asyncio.to_thread(create_home)))
            result = await self._start_session(session, info, snapshot, allow_builtins, flags)
            if not session.temporary and info.identity is not None and start_epoch == self.model_epoch:
                self._remember_models(catalog(result), info.identity)
            return result
        except BaseException:
            await session.close_unlocked()
            raise

    def _own_slot(self, session, slot, home, epoch):
        self._active_resume_slots.add(slot)
        session._active_slots = self._active_resume_slots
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
            if session.retire_on_release or current_epoch(self.auth_data_root) != record.auth_epoch:
                raise AgyError("AUTH", "登录状态已变化，会话恢复已中止。")
            result = await client.resume_session(record.acp_session_id, workspace, servers)
        else:
            result = await client.new_session(workspace, servers)
        self._check_launch(info)
        session.cli_identity = info.identity
        session.cli_version = info.version
        session.tier_id = getattr(client, "session_tier_id", None)
        if record and record.tier_id and session.tier_id and record.tier_id != session.tier_id:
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
        if not self.can_try_resume(key, tombstone) or session.temporary:
            return None
        binding = _resume_key(key)
        record = self.resume_store.get(binding)
        if not record:
            return None
        start_epoch = self.model_epoch
        info = await self.launch_info()
        async with session.lifecycle:
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用。")
            if session.client is not None or self.resume_store.get(binding) != record:
                return None
            home = verify_persisted_home(self.resume_root, record.slot_id)
            flags = self._tool_flags(info, snapshot, allow_builtins)
            has_mcp, read_allowed, search_allowed = flags
            mismatch = match_persisted_binding(
                record, expected_provider_hash=digest(provider_id),
                expected_instance_identity=self.instance_identity, expected_session_key=binding,
                expected_auth_epoch=current_epoch(self.auth_data_root),
                expected_auth_bridge=self.settings.auth_bridge, expected_cli_identity=info.identity,
                expected_cli_version=info.version, expected_policy_fingerprint=policy_fingerprint(
                    self.settings, allow_builtins=allow_builtins, read_allowed=read_allowed,
                    search_allowed=search_allowed, has_mcp=has_mcp,
                ),
                expected_agents_md_hash=file_sha256(home / "workspace" / "AGENTS.md") if home else None,
                now=time.time(),
            )
            if (mismatch or not home or start_epoch != self.model_epoch
                    or flags != (record.has_mcp, record.read_allowed, record.search_allowed)):
                self.resume_store.delete(binding, slot_id=record.slot_id)
                return None
            decision = check_persisted_reuse(
                record, request, model, effort, snapshot,
                allow_builtins=allow_builtins, tombstone=tombstone,
            )
            if not decision.reuse:
                self.resume_store.delete(binding, slot_id=record.slot_id)
                return None

            # 先原子消费同一槽位，挂起前崩溃只能留下无索引的孤儿目录。
            if not self.resume_store.delete(binding, delete_dir=False, slot_id=record.slot_id):
                return None
            self._own_slot(session, record.slot_id, home, record.auth_epoch)
            session.resume_key = binding
            try:
                await _join_owned(asyncio.create_task(asyncio.to_thread(scrub_auth_file, home)))
                if self.settings.auth_bridge:
                    await _join_owned(asyncio.create_task(asyncio.to_thread(bridge_auth, home)))
                result = await self._start_session(
                    session, info, snapshot, allow_builtins, flags, record,
                )
                await select_fn(
                    session.client, result, model, effort, fallback_effort=self.settings.thought_level,
                )
                self._check_launch(info)
                if start_epoch != self.model_epoch or current_epoch(self.auth_data_root) != record.auth_epoch:
                    raise AgyError("AUTH", "登录状态已变化，会话恢复已中止。")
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
                await session.close_unlocked()
                if not isinstance(exc, Exception) or (
                    isinstance(exc, AgyError) and exc.code in {"AUTH", "POLICY", "CLI_CHANGED", "CLOSED"}
                ):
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
                try:
                    self.resume_store.prune_expired(active_slots=self._active_resume_slots)
                except OSError:
                    logger.warning("AGY 过期恢复目录清理失败，将重试。")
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
