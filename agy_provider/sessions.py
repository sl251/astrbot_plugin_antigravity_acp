"""Bounded native process pool; AstrBot history is the source of truth."""

import asyncio
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from weakref import WeakSet
from dataclasses import dataclass, field
from pathlib import Path

from astrbot.api import logger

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
from .telemetry import TelemetryTracker, TurnMeter
from .tools import ToolBroker, ToolSnapshot, result_text_bytes
from .transport import AcpClient, Event, image_capability

_UNSET = object()
_MAX_LATE_TOOL_RESULT_AGE = 3600

_UPSTREAM_CAPACITY_NOTICE_RE = re.compile(
    r"^⚠\ufe0f?\s+API error \(attempt \d+\): UNAVAILABLE \(code 503\): "
    r"No capacity available for model \S+ on the server$"
)


def strip_upstream_capacity_notices(text: str) -> tuple[str, int]:
    """Remove CLI 503 capacity retry lines and extra blank lines around them."""
    if not text:
        return text, 0
    kept: list[str] = []
    pending_blanks: list[str] = []
    removed = 0
    after_notice = False
    had_blank_before_notice = False

    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if _UPSTREAM_CAPACITY_NOTICE_RE.match(stripped):
            removed += 1
            if pending_blanks:
                had_blank_before_notice = True
            pending_blanks.clear()
            after_notice = True
        elif stripped == "":
            pending_blanks.append(line)
        else:
            if kept:
                if not after_notice:
                    kept.extend(pending_blanks)
                elif pending_blanks or had_blank_before_notice:
                    kept.append(pending_blanks[0] if pending_blanks else "\n")
            pending_blanks.clear()
            after_notice = False
            had_blank_before_notice = False
            kept.append(line)

    if removed == 0:
        return text, 0
    if not after_notice:
        kept.extend(pending_blanks)
    elif kept:
        kept[-1] = kept[-1].rstrip("\r\n")
    return "".join(kept), removed


@dataclass
class SentWindow:
    hashes: list[str] = field(default_factory=list)
    omitted_messages: int = 0
    window_hash: str = ""


@dataclass
class ReuseDecision:
    reuse: bool
    reasons: list[str]
    history_relation: str  # exact / host_trim / rewrite / append_gap / unknown


def compare_history(expected: list[str], incoming: list[str]) -> str:
    """Compare incoming host history hashes against session host_expected."""
    if not expected:
        return "unknown"
    if expected == incoming:
        return "exact"
    if 0 < len(incoming) < len(expected) and expected[-len(incoming) :] == incoming:
        return "host_trim"
    if len(incoming) > len(expected) and incoming[: len(expected)] == expected:
        return "append_gap"
    return "rewrite"


def classify_rebuild(
    session,
    request: ConversationInput,
    tombstone: object = None,
    *,
    temporary: bool = False,
    model: object = _UNSET,
    effort: object = _UNSET,
    snapshot: object = _UNSET,
    allow_builtins: object = _UNSET,
) -> list[str]:
    """Collect all matching rebuild reasons in deterministic diagnostic order."""
    incoming = request.hashes[:-1]
    expected = getattr(session, "host_expected", None)
    if expected is None:
        expected = getattr(session, "expected", [])
    history_relation = compare_history(expected, incoming)
    reasons: list[str] = []

    if temporary:
        reasons.append("no_identity")
    elif tombstone:
        if isinstance(tombstone, str):
            reasons.append(tombstone)
        elif isinstance(tombstone, (list, tuple)):
            reasons.extend(str(item) for item in tombstone if item)

    client = getattr(session, "client", None)
    if client is None:
        if not temporary and not tombstone:
            reasons.append("runtime_restart" if incoming else "cold_start")
    else:
        if not getattr(client, "alive", False) or not getattr(client, "reusable", True):
            reasons.append("process_dead")
        if (
            getattr(session, "system_hash", "") != request.system_hash
            or getattr(session, "system_structured", False)
            != getattr(request, "system_structured", False)
            or getattr(request, "force_rebuild", False)
        ):
            reasons.append("system_changed")
        if model is not _UNSET and getattr(session, "model", "") != model:
            reasons.append("model_changed")
        if effort is not _UNSET and getattr(session, "effort", "") != effort:
            reasons.append("effort_changed")
        if snapshot is not _UNSET:
            req_tool_hash = (
                snapshot.fingerprint
                if (snapshot is not None and getattr(snapshot, "tools", None))
                else ""
            )
            if getattr(session, "tool_hash", "") != req_tool_hash:
                reasons.append("tool_hash_changed")
        if (
            allow_builtins is not _UNSET
            and getattr(session, "allow_builtins", False) != bool(allow_builtins)
            and "tool_hash_changed" not in reasons
        ):
            reasons.append("tool_hash_changed")
        broker = getattr(session, "broker", None)
        if broker is not None and max(len(getattr(broker, "seen", ())),
                                      len(getattr(broker, "read_decisions", ())),
                                      len(getattr(broker, "search_seen", ()))) >= 4000:
            reasons.append("tool_ledger_limit")
        if history_relation == "host_trim":
            reasons.append("history_host_trim")
        elif history_relation == "rewrite":
            reasons.append("history_rewrite")
        elif history_relation == "append_gap":
            reasons.append("history_append_gap")
        elif history_relation == "unknown" and not reasons:
            reasons.append("cold_start")

    seen: set[str] = set()
    unique: list[str] = []
    for reason in reasons:
        if reason not in seen:
            seen.add(reason)
            unique.append(reason)
    return unique


def decide_reuse(
    session,
    request: ConversationInput,
    model: str,
    effort: str,
    snapshot: ToolSnapshot | None = None,
    *,
    temporary: bool = False,
    tombstone: object = None,
    allow_builtins: object = _UNSET,
) -> ReuseDecision:
    expected = getattr(session, "host_expected", None)
    if expected is None:
        expected = getattr(session, "expected", [])
    history_relation = compare_history(expected, request.hashes[:-1])
    reasons = classify_rebuild(
        session,
        request,
        tombstone,
        temporary=temporary,
        model=model,
        effort=effort,
        snapshot=snapshot,
        allow_builtins=allow_builtins,
    )
    reuse = not reasons and history_relation == "exact"
    return ReuseDecision(reuse=reuse, reasons=reasons, history_relation=history_relation)


@dataclass
class TimedOutTool:
    signal: asyncio.Event
    expires_at: float
    history_hashes: list[str]
    source_revision: str | None
    transient_hash: str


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
    closing_previous_client: bool = False
    generation: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    last_turn: dict | None = None
    settling_meter: TurnMeter | None = field(default=None, repr=False, compare=False)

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
        try:
            try:
                if self.broker:
                    await self.broker.close()
                    self.broker = None
            finally:
                if self.client:
                    await self.client.close()
                    self.client = None
        finally:
            if self.home and self.client is None:
                await asyncio.to_thread(remove_tree_robust, self.home, strict=True)
                self.home = None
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


class Runtime:
    def __init__(self, settings: Settings, root: Path, *, clock=time.monotonic):
        self.settings = settings
        self.clock = clock
        self.admin_secret = secrets.token_bytes(32)
        self.root = windows_long_path(root / ("runtime-" + uuid.uuid4().hex))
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
        self.model_refresh_acquired = None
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
            cost_log_enabled=settings.cost_log_enabled, clock=clock
        )
        self.failure_guard = FailureGuard(clock=clock)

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
        """Under the pool condition, transfer the key and its slot to one closer."""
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
            self.telemetry.record_eviction(key, reason)
        return task

    def _claim_retiring_slot(self, key: str) -> bool:
        claimed = self.reservations.values()
        for retiring_key, (_, closer) in self.retiring.items():
            if retiring_key not in claimed and not closer.done():
                self.reservations[key] = retiring_key
                return True
        idle = ((k, s) for k, s in self.sessions.items() if not s.busy)
        victim = min(idle, key=lambda pair: pair[1].used_at, default=None)
        if victim is None:
            return False
        old_key, session = victim
        self._retire(old_key, session, "pool_evicted")
        self.reservations[key] = old_key
        return True

    async def _reserve(self, key: str, deadline: float, temporary=False) -> Session:
        owner = object()
        async with self.pool:
            try:
                while True:
                    if self.stopped:
                        raise AgyError("CLOSED", "插件已停用或重新加载。")
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError
                    claimed = self.reservation_owners.get(key) is owner
                    if (self.active_leases >= self.settings.max_concurrent
                            or key in self.retiring or (not claimed and key in self.reservations)):
                        with self.waiting():
                            await self.pool.wait()
                        continue
                    session = self.sessions.get(key)
                    if session is None:
                        held = len(self.sessions) + len(self.retiring)
                        held += sum(victim is None for victim in self.reservations.values())
                        slot_ready = claimed and self.reservations[key] is None
                        if slot_ready or held < self.settings.max_sessions:
                            session = self.sessions[key] = Session(used_at=self.clock())
                        elif not claimed:
                            if self.callers < self.settings.max_pending and self._claim_retiring_slot(key):
                                self.reservation_owners[key] = owner
                    if session is not None and not session.busy:
                        if not temporary and self.sweeper is None:
                            BACKGROUND_RUNTIMES.add(self)
                            self.sweeper = asyncio.create_task(self._sweep(), name="agy:idle-reaper")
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
    async def lease(self, key: str, temporary: bool, *, deadline: float | None = None):
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用或重新加载。")
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + self.settings.queue_timeout
        try:
            async with asyncio.timeout_at(deadline):
                session = await self._reserve(key, deadline, temporary)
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
        tools_mode = has_mcp or read_allowed or search_allowed
        def create_home():
            # The lifecycle lock covers the worker until it has stopped writing.
            # Publish ownership immediately after exclusive directory creation.
            session.home = allocate_home(self.root, canonical=tools_mode and read_allowed)
            populate_home(
                session.home, system, tools_mode=tools_mode, settings=self.settings,
                read_allowed=read_allowed, search_allowed=search_allowed, has_mcp=has_mcp,
            )

        try:
            await _join_owned(asyncio.create_task(asyncio.to_thread(create_home)))
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用。")
            if info.identity is not None and configured_binary_identity(self.settings) != info.identity:
                raise cli_changed()
            session.client = AcpClient(self.settings)
            await session.client.start(
                launch_args(
                    info,
                    session.home,
                    customizations_mode=self.settings.agy_customizations_mode,
                ),
                session.home / "workspace",
            )
            if info.identity is not None and configured_binary_identity(self.settings) != info.identity:
                raise cli_changed()
            servers = []
            if tools_mode:
                session.broker = ToolBroker(snapshot or ToolSnapshot(None), self.settings)
                if read_allowed and session.client.verified_read:
                    session.broker.read_workspace = session.home / "workspace"
                session.broker.client = session.client
                session.broker.audit_sink = self.record_tool_outcome
                if has_mcp:
                    servers = [await session.broker.start()]
                session.client.tool_broker = session.broker
            result = await session.client.new_session(
                session.home / "workspace", servers
            )
            if info.identity is not None and configured_binary_identity(self.settings) != info.identity:
                raise cli_changed()
            session.cli_identity = info.identity
            if session.broker:
                session.broker.session_id = session.client.session_id
            session.tool_hash = snapshot.fingerprint if has_mcp else ""
            session.allow_builtins = bool(allow_builtins)
            if self.stopped:
                raise AgyError("CLOSED", "插件已停用。")
            return result
        except BaseException:
            await session.close_unlocked()
            raise

    def invalidate_model_cache(self):
        self.model_epoch += 1
        self.model_cache.clear()
        self.model_cache_time = 0.0
        self.model_cache_identity = None

    async def get_models(self) -> list[str]:
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用。")
        # 创建和发布在途任务之间没有挂起点。queue_timeout 仅约束租约排队阶段，不截断启动握手。
        identity = configured_binary_identity(self.settings)
        if (
            identity is not None
            and identity == self.model_cache_identity
            and self.model_cache
            and time.monotonic() - self.model_cache_time < 300
        ):
            return list(self.model_cache)
        if identity != self.model_cache_identity:
            self.model_cache = []
            self.model_cache_identity = None
        if self.model_refresh is None:
            BACKGROUND_RUNTIMES.add(self)
            acquired = asyncio.Event()
            self.model_refresh_acquired = acquired
            self.model_refresh = asyncio.create_task(
                self._refresh_models(acquired, self.model_epoch)
            )
            self.model_refresh.add_done_callback(self._models_done)
        refresh_task = self.model_refresh
        acquired = self.model_refresh_acquired
        if acquired is not None and not acquired.is_set() and not refresh_task.done():
            wait_acquired = asyncio.create_task(acquired.wait())
            try:
                async with asyncio.timeout(self.settings.queue_timeout):
                    await asyncio.wait(
                        (wait_acquired, refresh_task),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
            except TimeoutError:
                raise AgyError("BUSY", "等待模型目录刷新排队超时。") from None
            finally:
                wait_acquired.cancel()
                await asyncio.gather(wait_acquired, return_exceptions=True)
        models, result_identity, result_epoch = await asyncio.shield(refresh_task)
        if self.stopped:
            raise AgyError("CLOSED", "插件已停用。")
        if result_epoch != self.model_epoch:
            raise AgyError("MODEL", "登录状态已变化，请重新获取模型目录。")
        if (
            result_identity is not None
            and result_identity != configured_binary_identity(self.settings)
        ):
            self.model_cache = []
            self.model_cache_identity = None
            raise cli_changed()
        return list(models)

    def _models_done(self, task):
        if not task.cancelled():
            task.exception()
        if self.model_refresh is task:
            self.model_refresh = None
            self.model_refresh_acquired = None
        self._unregister_idle_runtime()

    def _unregister_idle_runtime(self):
        if self.sweeper is None and not self.retiring and self.model_refresh is None:
            BACKGROUND_RUNTIMES.discard(self)

    async def _refresh_models(
        self,
        acquired: asyncio.Event | None = None,
        epoch: int | None = None,
    ):
        async with self.lease(uuid.uuid4().hex, temporary=True) as session:
            if acquired is not None:
                acquired.set()
            start_epoch = self.model_epoch if epoch is None else epoch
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
            self.model_cache = models
            self.model_cache_identity = identity
            self.model_cache_time = time.monotonic()
        return models, identity, start_epoch

    async def stream(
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
        temporary = key is None
        local_meter = meter
        if local_meter is None:
            local_meter = self.telemetry.start_turn(
                provider=provider_id,
                session_key_raw=key,
                mode="tools" if ((snapshot and snapshot.tools) or allow_builtins) else "chat",
                model=model if model in self.model_cache else "",
                effort=effort,
                system_bytes=request.system_bytes,
                transient_bytes=len((request.transient_data or "").encode()),
                tool_schema_bytes=getattr(snapshot, "schema_bytes", 0) if snapshot else 0,
            )

        async with self.lease(key or uuid.uuid4().hex, temporary, deadline=queue_deadline) as session:
            tail = tool_continuation_tail(request.messages)
            if late_tool_result:
                timed_out_tool = session.timed_out_tool
                if (
                    tail is None
                    or timed_out_tool is None
                    or timed_out_tool.signal is not host_signal
                    or timed_out_tool.signal.is_set()
                    or time.monotonic() >= timed_out_tool.expires_at
                    or not session.matches_live_context(request, model, effort)
                    or request.source_revision != timed_out_tool.source_revision
                    or request.transient_hash != timed_out_tool.transient_hash
                    or request.hashes[:tail.tool_index] != timed_out_tool.history_hashes
                    or session.broker is None
                ):
                    raise AgyError(
                        "TOOL_TIMEOUT", "原工具执行已超时，迟到结果已失效或与原工具轮不匹配。",
                        no_retry=True, no_fallback=True,
                    )
            elif finalizing and host_signal is not None and tail is not None:
                # Accept only one closed exchange appended to the completed
                # no-tool finalization of this live host run, as quoted history.
                if (
                    session.finalization_signal is not host_signal
                    or not session.matches_live_context(request, model, effort)
                    or tail.tool_index < 1
                    or not request.messages[tail.tool_index - 1].get("tool_calls")
                    or request.hashes[:tail.tool_index - 1] != session.host_expected[:-1]
                    or tail.call_id in self.tool_outcomes
                ):
                    raise AgyError("TOOL_STALE", "无工具收尾已过期或历史不匹配，拒绝旧工具结果。")
            protected_tail = tail
            if finalizing and tail is None:
                protected_tail = tool_continuation_tail(request.messages[:-1], allow_historical=True)
            if (late_tool_result or finalizing) and protected_tail is not None:
                index = protected_tail.tool_index
                annotations = request.messages[index + 1]["content"] if protected_tail.has_images else None
                result_text_bytes(request.messages[index]["content"], annotations,
                                  session.broker.result_bytes if late_tool_result else 0,
                                  self.settings.tool_result_bytes)
            session.finalization_signal = None
            session.timed_out_tool = None
            local_meter.bind_session(session)
            completed = False
            output_seen = False
            failure_exc: BaseException | None = None
            cancelled = False
            generation_started = False
            last_tool = None
            try:
                if not continuation and provider_id:
                    check = await self.failure_guard.check_empty_only(
                        (provider_id, model),
                        request_fingerprint,
                        logical_request_id,
                        session_key=key,
                        empty_ttl=self.settings.empty_dedupe_ttl,
                        continuation=continuation,
                    )
                    if not check.allowed:
                        if claimed_half_open:
                            claimed_half_open.release()
                        claimed_half_open = None
                        local_meter.origin_turn_id = check.origin_turn_id
                        local_meter.finish(status="short_circuited", error_code="EMPTY")
                        raise AgyError(
                            "EMPTY",
                            f"AGY 短期抑制重复 EMPTY 请求（origin_turn_id={check.origin_turn_id}，"
                            f"请约 {check.retry_after} 秒后再试）。",
                            retry_after=check.retry_after,
                            origin_turn_id=check.origin_turn_id,
                            no_retry=True,
                        )

                tombstone = None if temporary else self.telemetry.consume_tombstone(key)
                decision = decide_reuse(
                    session,
                    request,
                    model,
                    effort,
                    snapshot,
                    temporary=temporary,
                    tombstone=tombstone,
                    allow_builtins=allow_builtins,
                )
                local_meter.set_decision(
                    reused=decision.reuse, reasons=decision.reasons,
                    history_relation=decision.history_relation,
                )
                context = request.prompt_context
                if decision.reuse:
                    turn_index = session.turn_counter + 1
                    sent_start = len(request.messages) - 1
                    prompt, omitted = prompt_blocks(
                        request.messages[-1:], self.settings.history_bytes
                    )
                    replay_bytes = 0
                else:
                    turn_index = 1
                    prompt, omitted = prompt_blocks(
                        request.messages, self.settings.history_bytes,
                        protected_tool=protected_tail.tool_index if protected_tail and (late_tool_result or finalizing) else None,
                    )
                    sent_start = omitted
                    replay_bytes = sum(
                        len(block.get("text", "").encode())
                        for block in prompt
                        if block.get("type") == "text"
                    )
                    system_for_home = (
                        (
                            f"{context.stable_system}\n\n{TRANSIENT_SYSTEM_NOTICE}"
                            if context.stable_system
                            else TRANSIENT_SYSTEM_NOTICE
                        )
                        if context.structured
                        else request.system
                    )
                    try:
                        if allow_builtins:
                            result = await self.open(
                                session, system_for_home, snapshot, allow_builtins=True,
                            )
                        else:
                            result = await self.open(session, system_for_home, snapshot)
                    finally:
                        local_meter.bind_session(session)
                    assert session.client
                    await select(session.client, result, model, effort,
                                 fallback_effort=self.settings.thought_level)
                    session.system_hash = request.system_hash
                    session.system_structured = request.system_structured
                    session.model, session.effort = model, effort
                    session.had_transient = False

                local_meter.mode = "tools" if session.broker is not None else "chat"

                # select() validated this id against the CLI catalog, including on
                # the retained session's initial negotiation.
                local_meter.model = model
                selection = getattr(session.client, "model_selection", None)
                if selection is not None:
                    local_meter.effort = selection.effective_effort
                prompt = attach_transient_data(
                    prompt,
                    context,
                    turn_index,
                    had_transient=session.had_transient,
                )
                if not decision.reuse and any(
                    block["type"] == "text" and "/" in block["text"] for block in prompt
                ):
                    assert session.client
                    await session.client.wait_for_available_commands()
                    if self.stopped:
                        raise AgyError("CLOSED", "插件已停用。")
                prompt = neutralize_slash_commands(
                    prompt, extra_commands=getattr(session.client, "available_commands", ())
                )
                prompt_bytes = sum(
                    len(block.get("text", "").encode())
                    for block in prompt
                    if block.get("type") == "text"
                )
                local_meter.set_decision(
                    reused=decision.reuse,
                    reasons=decision.reasons,
                    history_relation=decision.history_relation,
                    prompt_bytes=prompt_bytes,
                    replay_bytes=replay_bytes,
                    omitted_messages=omitted,
                    native_session_id=getattr(session.client, "session_id", None),
                )

                if omitted:
                    yield Event("history_trimmed", result={"omitted_messages": omitted})
                    if self.stopped:
                        raise AgyError("CLOSED", "插件已停用。")
                assert session.client
                if any(
                    p.get("type") == "image" for p in prompt
                ) and not image_capability(session.client.capabilities):
                    raise AgyError(
                        "IMAGE_CAPABILITY", "当前 CLI/model 没有声明图片输入能力。"
                    )
                client, broker = session.client, session.broker
                client.on_auto_builtin = local_meter.mark_auto_builtin_possible
                if broker:
                    session.broker.count = 0
                    session.broker.result_bytes = 0
                    session.broker.notifications.clear()
                    session.broker.read_calls.clear()
                    session.broker.read_args.clear()
                    session.broker.search_calls.clear()
                    session.broker.search_args.clear()
                    session.broker.on_builtin_call = local_meter.record_builtin_call
                text_parts = []
                # Reset before a reused client's next turn, including errors
                # before its async generator starts writing the prompt.
                session.client.prompt_sent = False
                generation_started = True
                turn = tool_events(session.client, prompt, session.broker)
                try:
                    async for event in turn:
                        local_meter.observe_client(client)
                        if event.kind == "usage":
                            payload = event.result or {}
                            local_meter.observe_usage(
                                payload, source=payload.get("source", "acp_update")
                            )
                            continue
                        if event.kind == "tools":
                            local_meter.record_tool_call()
                            last_tool = event.result["call"]
                        if event.kind == "thought":
                            output_seen = True
                        if event.kind == "text":
                            text_parts.append(event.text)
                            if event.text.strip():
                                output_seen = True
                        if event.kind == "done":
                            result = event.result or {}
                            local_meter.observe_usage(result, source="acp_terminal")
                            reason = result.get("stopReason")
                            if reason == "cancelled":
                                raise AgyError("CANCELLED", "AGY 取消了本轮请求。")
                            if not isinstance(reason, str):
                                raise AgyError("PROTOCOL", "ACP 终态原因类型无效。")
                            if reason not in {"end_turn", "max_tokens"}:
                                raise AgyError(
                                    "STOP",
                                    "AGY 未正常结束本轮，请在 CLI 检查限制或拒绝原因。",
                                )
                            raw_answer = "".join(text_parts)[len(request.consumed_text) :]
                            answer, stripped_notices = strip_upstream_capacity_notices(
                                raw_answer
                            )
                            if not answer.strip():
                                if result.get("agy_retry_error"):
                                    raise classified_error(result["agy_retry_error"])
                                if stripped_notices:
                                    logger.warning(
                                        "AGY 丢弃了 %s 条上游容量告警，剩余正文为空。",
                                        stripped_notices,
                                    )
                                    raise AgyError(
                                        "RATE_LIMIT",
                                        "AGY 上游容量不可用，请稍后重试。",
                                    )
                                if reason == "end_turn" and getattr(session.client, "permission_errors", None):
                                    if any(is_known_builtin(d.tool_name) for d in session.client.permission_errors):
                                        raise BuiltinDenied()
                                    if session.broker is None:
                                        raise AgyError(
                                            "TOOL_PERMISSION",
                                            "AGY 工具权限请求被安全策略拒绝，随后 CLI 结束了本轮且未返回正文。"
                                            "当前会话未启用工具，请继续正常提问。",
                                        )
                                    raise AgyError(
                                        "TOOL_PERMISSION",
                                        "AGY 工具权限请求被安全策略拒绝，随后 CLI 结束了本轮且未返回正文。"
                                        "可能是内置工具被拒后 CLI 未将拒绝结果回喂模型；"
                                        "请使用已暴露的 AstrBot MCP 工具，或改用纯聊天模式。",
                                    )
                                raise AgyError("EMPTY", "AGY 没有返回正文。")
                            if stripped_notices:
                                logger.warning(
                                    "AGY 已过滤 %s 条上游容量告警，仅保留正文。",
                                    stripped_notices,
                                )
                            assistant_hash = digest(
                                {"role": "assistant", "content": answer}
                            )
                            sent_hashes = request.hashes
                            session.host_expected = sent_hashes + [assistant_hash]
                            if finalizing and tail is None:
                                session.finalization_signal = host_signal
                            if request.persisted_user is not None:
                                index, persisted_hash = request.persisted_user
                                session.host_expected[index] = persisted_hash
                            # Include tool exchanges appended while the prompt was in flight.
                            window_tail = sent_hashes[sent_start:] + [assistant_hash]
                            if decision.reuse and session.sent_window is not None:
                                session.sent_window.hashes.extend(window_tail)
                                session.sent_window.window_hash = digest(
                                    session.sent_window.hashes
                                )
                            else:
                                session.sent_window = SentWindow(
                                    hashes=window_tail,
                                    omitted_messages=omitted,
                                    window_hash=digest(window_tail),
                                )
                            session.turn_counter = turn_index
                            session.had_transient = bool(
                                context.structured
                                and context.transient_data not in (None, "")
                                and not context.clear_transient
                            )
                            if provider_id:
                                self.failure_guard.record_success((provider_id, model))
                            if claimed_half_open:
                                claimed_half_open.consume()
                            completed = True
                            local_meter.finish(status="ok")
                            event = Event("done", text=answer, result=result)
                        yield event
                finally:
                    await turn.aclose()
            except (asyncio.CancelledError, GeneratorExit) as exc:
                cancelled = True
                failure_exc = exc
                raise
            except BaseException as exc:
                failure_exc = exc
                if isinstance(exc, AgyError) and exc.rpc_stage != "idle":
                    local_meter.rpc_stage = exc.rpc_stage
                raise
            finally:
                if generation_started:
                    client.on_auto_builtin = None
                    local_meter.observe_client(client)
                    local_meter.auto_builtin_possible |= getattr(client, "auto_builtin_possible", False)
                    if broker:
                        broker.active_snapshot = broker.snapshot
                        broker.on_builtin_call = None
                        broker.read_calls.clear()
                        broker.read_args.clear()
                        broker.search_calls.clear()
                        broker.search_args.clear()
                # Partial/cancelled turns never become a reusable history prefix.
                short_circuited = (
                    isinstance(failure_exc, AgyError) and failure_exc.no_retry
                    and not local_meter.request_sent
                )
                if short_circuited:
                    if claimed_half_open:
                        claimed_half_open.release()
                elif not completed:
                    latest_usage = (
                        getattr(client, "latest_usage", None)
                        if generation_started and local_meter.request_sent else None
                    )
                    if latest_usage is not None:
                        latest_source = (
                            getattr(client, "latest_usage_source", None)
                            or "acp_error"
                        )
                        local_meter.observe_usage(
                            {"usage": latest_usage},
                            source=latest_source,
                        )
                    retain_for_late_result = False
                    if last_tool is not None and last_tool.execution_timed_out:
                        error_code = "TOOL_TIMEOUT"
                        cancelled = False
                        self.tool_timeouts[last_tool.id] = None
                        if len(self.tool_timeouts) > 256:
                            del self.tool_timeouts[next(iter(self.tool_timeouts))]
                        if (
                            host_signal is not None
                            and not host_signal.is_set()
                            and not self.stopped
                            and session.client is not None
                            and session.client.alive
                        ):
                            # Never reuse the interrupted native prompt. Keep the
                            # live session as proof for a single history rebuild.
                            text = "".join(text_parts)[len(request.consumed_text):]
                            session.timed_out_tool = TimedOutTool(
                                host_signal,
                                time.monotonic()
                                + min(self.settings.idle_ttl, _MAX_LATE_TOOL_RESULT_AGE),
                                request.hashes + [digest(last_tool.assistant_message(text))],
                                request.source_revision,
                                request.transient_hash,
                            )
                            session.host_expected.clear()
                            retain_for_late_result = True
                    else:
                        error_code = (
                            failure_exc.code if isinstance(failure_exc, AgyError)
                            else "CANCELLED" if cancelled else "UPSTREAM"
                        )
                    if not temporary and not self.stopped:
                        if cancelled or error_code == "CANCELLED":
                            tombstone_reason = "abort"
                        elif error_code in {"TRANSPORT", "STARTUP_EXIT"} or (
                            session.client is not None
                            and not getattr(session.client, "alive", True)
                        ):
                            tombstone_reason = "process_dead"
                        else:
                            tombstone_reason = "previous_error"
                        self.telemetry.record_eviction(key, tombstone_reason)
                    if provider_id and not cancelled:
                        self.failure_guard.record_failure(
                            (provider_id, model),
                            request_fingerprint,
                            error_code,
                            origin_turn_id=local_meter.turn_id,
                            retry_after=getattr(failure_exc, "retry_after", None),
                            logical_request_id=logical_request_id,
                            session_key=key,
                            empty_ttl=self.settings.empty_dedupe_ttl,
                            quota_ttl=self.settings.quota_cooldown,
                            continuation=continuation,
                        )
                        if claimed_half_open:
                            claimed_half_open.consume()
                    elif claimed_half_open:
                        claimed_half_open.release()
                    local_meter.observe_output(
                        has_output=output_seen or local_meter.tool_calls > 0
                    )
                    local_meter.no_fallback |= getattr(failure_exc, "no_fallback", False)
                    local_meter.finish(
                        status="cancelled" if cancelled else "error",
                        error_code=error_code,
                    )
                    session.retire_on_release = not retain_for_late_result
                elif local_meter.context["upstream_compaction_detected"]:
                    # Delivery/host tool continuations have reached a terminal
                    # state. Never retire midway through a tool side effect.
                    if not temporary and not self.stopped:
                        self.telemetry.record_eviction(key, "upstream_compaction_detected")
                    session.retire_on_release = True

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(min(30, self.settings.idle_ttl))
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
            self.model_refresh.cancel()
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


async def tool_events(client, prompt, broker):
    """Multiplex MCP pending calls without blocking ACP's stdout reader."""
    source = client.generate(prompt)
    next_event = next_call = None
    try:
        next_event = asyncio.create_task(anext(source))
        if broker:
            next_call = asyncio.create_task(broker.ready.get())
        while True:
            tasks = [t for t in (next_event, next_call) if t]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if next_event.done():
                try:
                    event = next_event.result()
                except StopAsyncIteration:
                    return
                yield event
                next_event = asyncio.create_task(anext(source))
            elif next_call and next_call.done():
                call = next_call.result()
                if call.id in broker.pending and not call.future.done():
                    yield Event(
                        "tools",
                        result={"call": call, "broker": broker, "client": client},
                    )
                next_call = asyncio.create_task(broker.ready.get())
    finally:
        tasks = [t for t in (next_event, next_call) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await source.aclose()
