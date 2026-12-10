"""持有宿主适配器的共享配置、实例注册表与只读监控投影。"""

import asyncio
import re
from weakref import WeakSet

from .config import Settings
from .errors import AgyError
from .process import _join_owned

PROVIDER_TYPE = "agy_acp"
OWNER = "sl251/astrbot_plugin_antigravity_acp"
DEFAULT_CONFIG = {
    "id": PROVIDER_TYPE,
    "type": PROVIDER_TYPE,
    "provider": PROVIDER_TYPE,
    "provider_type": "chat_completion",
    "enable": False,
    "key": [""],
    "model": "",
    "modalities": ["text"],
    "custom_extra_body": {
        "agy_thought_level": "default",
        "agy_tools_mode": "inherit",
    },
}
_settings = Settings()
_instances: WeakSet = WeakSet()

_provider_cls: type | None = None


def register_provider_class(cls):
    """登记适配器类型，避免注册表反向导入适配器模块。"""
    global _provider_cls
    _provider_cls = cls


def register_instance(inst):
    """弱引用登记实例，包含面板临时创建的模型列表实例。"""
    _instances.add(inst)


def is_acp_provider(inst):
    """按已登记的适配器类型识别实例。"""
    return _provider_cls is not None and isinstance(inst, _provider_cls)


def current_settings():
    """返回当前共享配置对象。"""
    return _settings


def configure(settings: Settings):
    """替换新实例和未加载实例使用的共享配置。"""
    global _settings
    _settings = settings


async def terminate_all() -> None:
    from .sessions import BACKGROUND_RUNTIMES

    instances = list(_instances)
    remaining = BACKGROUND_RUNTIMES.difference(inst.runtime for inst in instances)
    results = await asyncio.gather(*(inst.terminate() for inst in instances),
                                   *(runtime.close() for runtime in remaining),
                                   return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


def active_instances() -> list:
    return [inst for inst in list(_instances) if not inst.runtime.stopped]


def instance_cost_snapshots() -> list[dict]:
    rows = []
    for inst in active_instances():
        extra = inst.provider_config.get("custom_extra_body") or {}
        tools_mode = extra.get("agy_tools_mode", "inherit")
        if tools_mode not in {"inherit", "chat", "tools"}:
            tools_mode = "invalid"
        effective_mode = (
            "tools"
            if inst.settings.enable_tools and tools_mode in {"inherit", "tools"}
            else "chat"
        )
        rows.append(
            {
                "provider_id": inst.provider_id,
                "model": inst.get_model(),
                "tools_mode": tools_mode,
                "effective_mode": effective_mode,
                "summary": inst.runtime.telemetry.summarize(),
                "pool": inst.runtime.pool_stats(),
            }
        )
    return rows


def session_admin_instance(manager, instance_id, *, writing=False):
    """按加载期生成的不透明实例标识定位当前运行实例，并核验宿主配置唯一性。"""
    if not isinstance(instance_id, str) or not re.fullmatch(r"[0-9a-f]{32}", instance_id):
        raise AgyError("CONFIG", "实例标识无效。")
    loaded = [
        (pid, inst) for pid, inst in manager.inst_map.items()
        if is_acp_provider(inst) and getattr(inst, "admin_id", None) == instance_id
    ]
    if len(loaded) != 1:
        if writing:
            raise AgyError("SESSION_NOT_FOUND", "会话已失效。")
        raise AgyError("PROVIDER_NOT_FOUND", "未找到唯一的 ACP 实例。")
    provider_id, inst = loaded[0]
    if inst.provider_id != provider_id:
        if writing:
            raise AgyError("SESSION_NOT_FOUND", "会话已失效。")
        raise AgyError("PROVIDER_NOT_FOUND", "未找到唯一的 ACP 实例。")
    matches = [row for row in manager.providers_config if row.get("id") == provider_id]
    config = manager.get_merged_provider_config(matches[0]) if len(matches) == 1 else {}
    if config.get("type") != PROVIDER_TYPE:
        if writing:
            raise AgyError("SESSION_NOT_FOUND", "会话已失效。")
        raise AgyError("PROVIDER_NOT_FOUND", "未找到唯一的 ACP 实例。")
    # 沿用 AstrBot 4.29.4 的真值启用判定，避免 enable: 1 等合法配置被误判停用。
    if not config.get("enable"):
        raise AgyError("PROVIDER_INACTIVE", "实例尚未启用或加载。")
    if inst.runtime.stopped:
        raise AgyError("CLOSED", "实例正在关闭。")
    return inst


def _iter_acp_instance_states(manager):
    """枚举宿主已配置的所有 ACP 实例及其当前运行态解析结果。"""
    from .telemetry import safe_label

    for config in list(manager.providers_config):
        merged = manager.get_merged_provider_config(config)
        if merged.get("type") != PROVIDER_TYPE:
            continue
        provider_id = config.get("id")
        inst = manager.inst_map.get(provider_id)
        active = (is_acp_provider(inst) and not inst.runtime.stopped
                  and inst.provider_id == provider_id)
        settings = inst.settings if active else _settings
        running_config = inst.provider_config if active else merged
        tools_mode = (running_config.get("custom_extra_body") or {}).get("agy_tools_mode", "inherit")
        if tools_mode not in {"inherit", "chat", "tools"}:
            tools_mode = "invalid"
        effective_tools = settings.enable_tools and tools_mode in {"inherit", "tools"}
        model = safe_label(inst.get_model() if active else
                           merged.get("model") or (merged.get("model_config") or {}).get("model", ""))
        yield provider_id, merged, inst, active, tools_mode, effective_tools, model


def instance_monitor_snapshots(manager) -> list[dict]:
    """在宿主事件循环上同步投影，不等待、不读写外部数据、不调用 AGY。

    仅使用管理器的当前实例；弱引用集合还包含模型列表临时实例及已替换实例，
    不能作为此处的运行态来源。
    """
    from .telemetry import provider_tag, safe_context, safe_label

    rows = []
    for provider_id, merged, inst, active, tools_mode, effective_tools, model in _iter_acp_instance_states(manager):
        latest_context = {
            **safe_context({}), "source": "not_reported",
            "scope": "latest_live_session", "model": model,
        }
        if active:
            # 历史轮次不代表实时上下文；已关闭、失效、替换及不同模型的会话均不提供样本。
            samples = []
            for session in inst.runtime.sessions.values():
                if session.model != model or session.client is None or not session.client.alive:
                    continue
                sample = safe_context(session.client.context_usage.summary())
                if sample["observed_at"] is not None:
                    samples.append(sample)
            if samples:
                latest_context.update(max(samples, key=lambda s: s["observed_at"]))
                latest_context["source"] = "acp_usage_update"
        history_now = inst.runtime.telemetry.clock() if active else None
        rows.append({
            # 展示字段保持原 256 字符投影；管理请求使用加载期不透明 instance_id 避免完整 ID 进入 URL。
            "provider_id": safe_label(provider_id),
            "instance_id": inst.admin_id if active else None,
            "provider_tag": provider_tag(provider_id), "model": model,
            "enabled": bool(merged.get("enable")),
            "tools_mode": tools_mode, "effective_mode": "tools" if effective_tools else "chat",
            "tools_enabled": bool(effective_tools),
            "runtime_state": "active" if active else "configured",
            "pool": inst.runtime.pool_stats() if active else None,
            "summary": inst.runtime.telemetry.monitor_summary(now=history_now) if active else None,
            "history_storage": inst.runtime.telemetry.history_storage if active else None,
            "latest_context": latest_context,
            "recent_turns": inst.runtime.telemetry.safe_recent_turns(20, now=history_now) if active else [],
        })
    return rows


def instance_turn_history_snapshots(manager, limit: int | None = None) -> list[dict]:
    """同步导出各 ACP 实例近 24 小时脱敏历史调用明细（只读内存快照）。"""
    from .telemetry import MAX_HISTORY_TURNS, provider_tag, safe_label

    if limit is None:
        limit = MAX_HISTORY_TURNS
    rows = []
    for provider_id, merged, inst, active, tools_mode, effective_tools, model in _iter_acp_instance_states(manager):
        if active:
            history_now = inst.runtime.telemetry.clock()
            turns = inst.runtime.telemetry.safe_turn_history(limit, now=history_now)
            total_turns = len(inst.runtime.telemetry.history)
        else:
            turns = []
            total_turns = None
        rows.append({
            "provider_id": safe_label(provider_id),
            "provider_tag": provider_tag(provider_id),
            "model": model,
            "enabled": bool(merged.get("enable")),
            "tools_mode": tools_mode,
            "effective_mode": "tools" if effective_tools else "chat",
            "tools_enabled": bool(effective_tools),
            "runtime_state": "active" if active else "configured",
            "history_storage": inst.runtime.telemetry.history_storage if active else None,
            "total_turns": total_turns,
            "turns": turns,
        })
    return rows
