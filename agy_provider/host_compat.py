"""Reversible AstrBot runner compatibility, scoped to our ACP provider only.

The host's skills_like re-query cannot resume an already retained ACP prompt.
No tool schema/history protocol is changed here, and no native tool is replayed.
"""

import asyncio
import copy
import inspect
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any

from .errors import AgyError


@dataclass
class _Patch:
    reset: Any
    step: Any
    owner: str
    logger: Any
    enabled: bool = True
    reset_wrapper: Any = None
    step_wrapper: Any = None
    responses: Any = None
    fallback: Any = None
    responses_wrapper: Any = None
    fallback_wrapper: Any = None
    follow_up: Any = None
    follow_up_wrapper: Any = None


@dataclass
class _MixedRun:
    signal: Any
    skills_like: bool
    light_tools: Any = None
    temporary_id: str | None = None
    original_id: str | None = None


_patches: dict[type, _Patch] = {}
_replay_scope: ContextVar[Any] = ContextVar("agy_replay_scope", default=None)


def max_steps_notice(provider, signal) -> str | None:
    """Read the native runner's forced step from the current request scope."""
    scope = _replay_scope.get()
    if scope is None or signal is None:
        return None
    runner = scope["runner"]
    budget = getattr(runner, "_step_budget_max", None)
    if (
        runner.provider is provider
        and signal is getattr(runner, "_abort_signal", None)
        and getattr(getattr(runner, "req", None), "func_tool", None) is None
        and budget is not None
        and getattr(runner, "_step_budget_used", 0) > budget
    ):
        return getattr(runner, "MAX_STEPS_REACHED_PROMPT", None)
    return None


def _install_replay_guard(runner_cls, state):
    """Both checked runners advance to another candidate on a provider exception.

    Keep its native fallback policy before output. After an ACP no-replay
    failure, intercept subsequent candidates at the request boundary, so none
    of their providers are called. Do not mutate the configured candidate list.
    """
    state.responses = getattr(runner_cls, "_iter_llm_responses", None)
    state.fallback = getattr(runner_cls, "_iter_llm_responses_with_fallback", None)
    if not callable(state.responses) or not callable(state.fallback):
        state.logger.warning("AGY 宿主缺少 fallback 兼容接口，不能保证外部 fallback 不重放；请禁用宿主 fallback。")
        return

    @wraps(state.responses)
    def responses_wrapper(self, *args, **kwargs):
        scope = _replay_scope.get()
        if not state.enabled or scope is None or scope["runner"] is not self:
            return state.responses(self, *args, **kwargs)

        provider = getattr(self, "provider", None)
        signal = getattr(self, "_abort_signal", None)
        mixed = getattr(self, "_agy_mixed_run", None)
        uses_acp = _owned(provider, state)
        if (scope["blocked"] is None and signal is not None
                and mixed is not None and mixed.signal is signal):
            if mixed.skills_like:
                self.tool_schema_mode = "full" if uses_acp else "skills_like"
                # 4.29.4 also reads req.func_tool at execution time. Only
                # swap the two sets owned by this reset; max-steps clears it.
                if mixed.light_tools is not None:
                    raw = self._skill_like_raw_tool_set
                    current = self.req.func_tool
                    if current is raw or current is mixed.light_tools:
                        self.req.func_tool = raw if uses_acp else mixed.light_tools
            if mixed.temporary_id is not None:
                current_id = getattr(self.req, "session_id", None)
                if uses_acp and current_id == mixed.original_id:
                    self.req.session_id = mixed.temporary_id
                elif not uses_acp and current_id == mixed.temporary_id:
                    self.req.session_id = mixed.original_id
        if scope["blocked"] is None and not uses_acp:
            return state.responses(self, *args, **kwargs)

        async def guarded():
            if scope["blocked"] is not None:
                from astrbot.core.provider.entities import LLMResponse

                yield LLMResponse(role="err", completion_text=str(scope["blocked"]))
                return
            source = state.responses(self, *args, **kwargs)
            committed = False
            try:
                async for response in source:
                    committed = committed or bool(
                        (getattr(response, "completion_text", "") or "").strip()
                        or getattr(response, "tools_call_ids", None)
                    )
                    yield response
            except Exception as exc:
                if committed or isinstance(exc, AgyError) and exc.no_fallback:
                    failure = exc if isinstance(exc, AgyError) else AgyError("UPSTREAM", "交付后宿主请求失败。")
                    failure.no_retry = failure.no_fallback = True
                    scope["blocked"] = failure
                    scope["provider"] = provider
                    if failure is not exc:
                        raise failure from None
                raise
            finally:
                await source.aclose()

        return guarded()

    @wraps(state.fallback)
    def fallback_wrapper(self, *args, **kwargs):
        providers = [getattr(self, "provider", None),
                     *(getattr(self, "fallback_providers", None) or [])]
        source = state.fallback(self, *args, **kwargs)
        if not any(_owned(provider, state) for provider in providers):
            return source

        async def guarded():
            scope = {"runner": self, "blocked": None, "provider": None}
            try:
                while True:
                    # Set/reset around each advance, never across a yield:
                    # hosts may advance a generator from different tasks.
                    token = _replay_scope.set(scope)
                    try:
                        response = await anext(source)
                    except StopAsyncIteration:
                        return
                    finally:
                        _replay_scope.reset(token)
                    if scope["blocked"] is not None:
                        self.provider = scope["provider"]
                    yield response
            finally:
                try:
                    await source.aclose()
                finally:
                    if scope["blocked"] is not None:
                        self.provider = scope["provider"]

        return guarded()

    state.responses_wrapper = responses_wrapper
    state.fallback_wrapper = fallback_wrapper
    runner_cls._iter_llm_responses = responses_wrapper
    runner_cls._iter_llm_responses_with_fallback = fallback_wrapper


def _owned(provider, state):
    return state.enabled and getattr(provider, "agy_plugin_owner", None) == state.owner


class _SummaryProvider:
    """两版宿主压缩器只使用配置、模型名和无工具文本生成。"""

    def __init__(self, provider):
        self.provider = provider
        self.provider_config = provider.provider_config

    def get_model(self):
        return self.provider.get_model()

    async def text_chat(self, **kwargs):
        kwargs["tool_choice"] = "none"
        return await self.provider.text_chat(**kwargs)


class _AcpContextCounter:
    def __init__(self, counter, runner, state):
        self.counter = counter
        self.runner = runner
        self.state = state

    def count_tokens(self, messages, trusted_token_usage=0):
        # 4.29.4 feeds the previous response's total into every step, even
        # after compression and after new tool results. Zero requests a
        # fresh estimate, including on the first step of an old conversation.
        if _owned(self.runner.provider, self.state):
            trusted_token_usage = 0
        return self.counter.count_tokens(messages, trusted_token_usage)


async def _close_matching_turns(providers, signal, logger):
    """Await full ToolTurn.close, including stream/session lease release.

    Snapshot by signal identity, never by shared chat/session ID. ToolTurn.close
    cancels the retained prompt, joins its stream finalizers, and records handed
    off calls conservatively as unknown through ToolBroker.close.
    """
    if signal is None:
        return
    selected = []
    for provider in providers:
        runtime = getattr(provider, "runtime", None)
        selected.extend(turn for turn in getattr(runtime, "turns", {}).values() if turn.signal is signal)
    if not selected:
        return

    async def close_all():
        results = await asyncio.gather(
            *(turn.close() for turn in selected), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.error("AGY 原生 runner pending turn 清理异常；不会重放工具。")
        logger.info(
            "AGY 原生 runner 结束：清理 %s 个本轮 pending turn；"
            "未回填的已交接调用按 unknown 处理，不重放。",
            len(selected),
        )

    cleanup = asyncio.create_task(close_all(), name="agy:host-runner-cleanup")
    cancelled = None
    while True:
        try:
            await asyncio.shield(cleanup)
            break
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
            if cleanup.done():
                break
    cleanup.result()
    if cancelled:
        raise cancelled


def install_host_compat(runner_cls=None, *, owner=None, logger):
    """Install once, retaining whatever third-party chain is currently present.

    The plugin entry point supplies the logger from astrbot.api.
    Lazy imports let tests exercise the exact seam without an AstrBot install.
    OWNER must come from the provider source: historical owner strings must not
    broaden this scope. Production callers use the actual constant by default.
    """
    if logger is None:
        raise TypeError("logger must be supplied by the caller")
    if runner_cls is None:
        from astrbot.core.agent.runners.tool_loop_agent_runner import (
            ToolLoopAgentRunner,
        )

        runner_cls = ToolLoopAgentRunner
    if owner is None:
        from .provider import OWNER

        owner = OWNER
    current = _patches.get(runner_cls)
    if current is not None and current.enabled:
        if current.owner != owner:
            raise RuntimeError("AGY runner compatibility owner 冲突。")
        return
    state = _Patch(runner_cls.reset, runner_cls.step_until_done, owner, logger)
    signature = inspect.signature(state.reset)
    if not {"provider", "request", "tool_schema_mode"} <= set(signature.parameters):
        raise RuntimeError("AstrBot runner.reset 签名不兼容，不能安全安装 ACP 适配。")

    @wraps(state.reset)
    async def reset_wrapper(self, *args, **kwargs):
        if not state.enabled:
            return await state.reset(self, *args, **kwargs)
        bound = signature.bind(self, *args, **kwargs)
        self._agy_mixed_run = None
        provider = bound.arguments.get("provider")
        compressor = bound.arguments.get("llm_compress_provider")
        if _owned(compressor, state):
            bound.arguments["llm_compress_provider"] = _SummaryProvider(compressor)
        uses_acp = _owned(provider, state)
        fallback_providers = bound.arguments.get("fallback_providers") or ()
        if not uses_acp and not any(
            _owned(candidate, state) for candidate in fallback_providers
        ):
            return await state.reset(*bound.args, **bound.kwargs)
        if "custom_token_counter" in signature.parameters:
            counter = bound.arguments.get("custom_token_counter")
            if counter is None:
                from astrbot.core.agent.context.token_counter import EstimateTokenCounter

                counter = EstimateTokenCounter()
            bound.arguments["custom_token_counter"] = _AcpContextCounter(
                counter, self, state
            )
        requested_mode = bound.arguments.get("tool_schema_mode", "full")
        mixed = not uses_acp or any(not _owned(candidate, state) for candidate in fallback_providers)
        if uses_acp:
            bound.arguments["tool_schema_mode"] = "full"
            if requested_mode != "full":
                state.logger.info(
                    "AGY ACP 原生 runner：tool_schema_mode=%s -> full；"
                    "避免 skills_like 二次参数请求破坏 retained prompt 续接。",
                    requested_mode,
                )
        request = bound.arguments["request"]
        original_id = getattr(request, "session_id", None)
        temporary_id = None
        if not (original_id or getattr(getattr(request, "conversation", None), "cid", None)):
            # A request may be shared by nested runners; never write onto the
            # caller's object, model or global config. Each reset owns one ID.
            request = copy.copy(request)
            temporary_id = "agy-native-run:" + uuid.uuid4().hex
            if uses_acp:
                request.session_id = temporary_id
            bound.arguments["request"] = request
            state.logger.info(
                "AGY ACP 原生 runner：缺省会话使用独立 run 身份，不复用 QQ/父任务身份。"
            )
        result = await state.reset(*bound.args, **bound.kwargs)
        skills_like = requested_mode == "skills_like"
        if mixed and (skills_like or temporary_id is not None):
            run = _MixedRun(getattr(self, "_abort_signal", None), skills_like,
                            temporary_id=temporary_id, original_id=original_id)
            if skills_like and hasattr(self, "_skill_like_raw_tool_set"):
                # The newer runner selects tools without replacing req.func_tool.
                if uses_acp and self.req.func_tool:
                    raw = self.req.func_tool
                    run.light_tools = raw.get_light_tool_set()
                    self._skill_like_raw_tool_set = raw
                    self._tool_schema_param_set = raw.get_param_only_tool_set()
                elif self._skill_like_raw_tool_set is not None:
                    run.light_tools = self.req.func_tool
            self._agy_mixed_run = run
        return result

    @wraps(state.step)
    def step_wrapper(self, *args, **kwargs):
        # Capture before yielding: a later reset must not redirect cleanup to
        # the new runner's signal/runtime. None can never authorize cleanup.
        providers = [getattr(self, "provider", None), *(getattr(self, "fallback_providers", None) or [])]
        owned = [provider for provider in providers if _owned(provider, state)]
        signal = getattr(self, "_abort_signal", None)
        source = state.step(self, *args, **kwargs)
        if not owned:
            # Even generator identity/close semantics remain exactly native
            # for other providers and disabled third-party wrapper chains.
            return source

        async def scoped_step():
            try:
                async for response in source:
                    yield response
            finally:
                try:
                    await source.aclose()
                finally:
                    if state.enabled:
                        await _close_matching_turns(owned, signal, state.logger)

        return scoped_step()

    state.reset_wrapper, state.step_wrapper = reset_wrapper, step_wrapper
    _patches[runner_cls] = state
    runner_cls.reset, runner_cls.step_until_done = reset_wrapper, step_wrapper
    _install_replay_guard(runner_cls, state)
    state.follow_up = getattr(runner_cls, "follow_up", None)
    if callable(state.follow_up):
        @wraps(state.follow_up)
        def follow_up(self, *args, **kwargs):
            # 4.30 restarts the same step, potentially after a built-in side effect
            # invisible to the host. A declined ticket routes input to its own turn.
            if hasattr(self, "_steering_signal") and _owned(getattr(self, "provider", None), state):
                return None
            return state.follow_up(self, *args, **kwargs)

        state.follow_up_wrapper = runner_cls.follow_up = follow_up
    state.logger.info(
        "AGY ACP 原生 runner 兼容已安装：仅本插件 provider 使用 full、独立 run 身份和结束清理。"
    )


def uninstall_host_compat(runner_cls=None):
    """Disable captured wrappers, restore only attributes still exactly ours."""
    if runner_cls is None:
        from astrbot.core.agent.runners.tool_loop_agent_runner import (
            ToolLoopAgentRunner,
        )

        runner_cls = ToolLoopAgentRunner
    state = _patches.pop(runner_cls, None)
    if state is None:
        return
    state.enabled = False
    # functools.wraps can copy attributes onto somebody else's wrapper; exact
    # object identity (not a marker attribute) is the only safe restore test.
    if runner_cls.reset is state.reset_wrapper:
        runner_cls.reset = state.reset
    if runner_cls.step_until_done is state.step_wrapper:
        runner_cls.step_until_done = state.step
    if state.follow_up_wrapper is not None and runner_cls.follow_up is state.follow_up_wrapper:
        runner_cls.follow_up = state.follow_up
    if state.responses_wrapper is not None and runner_cls._iter_llm_responses is state.responses_wrapper:
        runner_cls._iter_llm_responses = state.responses
    if state.fallback_wrapper is not None and runner_cls._iter_llm_responses_with_fallback is state.fallback_wrapper:
        runner_cls._iter_llm_responses_with_fallback = state.fallback
    state.logger.info("AGY ACP 原生 runner 兼容已停用；保留第三方后装 patch。")


# Short public entry points for isolated container integration probes.
install = install_host_compat
uninstall = uninstall_host_compat
