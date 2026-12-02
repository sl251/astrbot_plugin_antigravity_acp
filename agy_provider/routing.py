"""全局本地 runner 路由与面板受限 ACP 管理操作。"""

from contextlib import asynccontextmanager
from copy import deepcopy
import hashlib
import hmac
import secrets
from collections import OrderedDict

from .errors import AgyError
from .process import cli_changed, configured_binary_identity

VALID_THOUGHT_LEVELS = ("default", "low", "medium", "high")
VALID_TOOLS_MODES = ("inherit", "chat", "tools")
PROVIDER_TYPE = "agy_acp"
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


def compute_acp_modalities(settings, tools_mode: str) -> list[str]:
    """根据全局总闸与实例模式统一计算宿主 modalities，绝不包含 audio。"""
    modalities = ["text"]
    if getattr(settings, "enable_tools", False) and tools_mode in {"inherit", "tools"}:
        modalities.append("tool_use")
    if getattr(settings, "enable_images", False):
        modalities.append("image")
    return modalities


def _effective_model(config):
    return config.get("model") or (config.get("model_config") or {}).get("model") or ""


def _safe_modalities(raw):
    """安全归一化 modalities 字段，避免畸形非列表配置触发 TypeError。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return (raw,)


def _inst_id(inst):
    cfg = getattr(inst, "provider_config", None)
    return cfg.get("id") if isinstance(cfg, dict) else None


def _capture_route_state(manager, reload_ids):
    """记录重载前的实例列表顺序与有效路由；无法保持有效路由时在写入前拒绝。"""
    insts = getattr(manager, "provider_insts", None)
    before_insts = list(insts) if isinstance(insts, (list, tuple)) else []
    previous_inst = getattr(manager, "curr_provider_inst", None)
    before_curr_id = _inst_id(previous_inst)
    route = routing_snapshot(manager)
    before_resolved_id = route.get("resolved_primary_id")
    before_ids = {_inst_id(inst) for inst in before_insts}
    affected_live = set(reload_ids) & before_ids
    if affected_live and not isinstance(insts, list):
        raise AgyError("ROUTE_MISMATCH", "当前宿主无法在重载后维持实例顺序，已中止写入以防切换默认路由。")
    if affected_live and before_resolved_id is None and route.get("resolution_reason") == "unknown":
        raise AgyError("ROUTE_MISMATCH", "无法确认重载前的有效默认路由，已中止写入以防路由漂移。")
    return {
        "before_insts": before_insts,
        "before_curr_id": before_curr_id,
        "before_resolved_id": before_resolved_id,
        "reload_ids": set(reload_ids),
    }


def _restore_route_state(manager, state, *, verify=True):
    """重载或回滚后恢复原实例顺序与当前指针，并校验有效默认路由未漂移。"""
    insts = getattr(manager, "provider_insts", None)
    inst_map = getattr(manager, "inst_map", {}) or {}
    if isinstance(insts, list) and state["before_insts"]:
        current = list(insts)
        ordered = []
        used = set()
        for old_inst in state["before_insts"]:
            pid = _inst_id(old_inst)
            replacement = inst_map.get(pid) if pid in state["reload_ids"] else old_inst
            if replacement is not None and replacement in current and id(replacement) not in used:
                ordered.append(replacement)
                used.add(id(replacement))
        for inst in current:
            if id(inst) not in used:
                ordered.append(inst)
                used.add(id(inst))
        insts[:] = ordered
    before_curr_id = state["before_curr_id"]
    if before_curr_id is not None:
        curr = inst_map.get(before_curr_id)
        if curr is not None and curr in (getattr(manager, "provider_insts", None) or []):
            manager.curr_provider_inst = curr
    if verify and state["before_resolved_id"] is not None:
        after = routing_snapshot(manager).get("resolved_primary_id")
        if after != state["before_resolved_id"]:
            raise AgyError("ROUTE_MISMATCH", "重载后有效默认路由发生漂移，已回滚配置。")


def _runtime_drift(loaded, merged):
    cfg = loaded.provider_config

    def options(config):
        extra = config.get("custom_extra_body")
        extra = extra if isinstance(extra, dict) else {}
        return (_effective_model(config), _safe_modalities(config.get("modalities")),
                extra.get("agy_thought_level", "default"), extra.get("agy_tools_mode", "inherit"))

    return options(cfg) != options(merged) or loaded.get_model() != _effective_model(merged)


def _verify_loaded(manager, row):
    merged = manager.get_merged_provider_config(row)
    loaded = manager.inst_map.get(row["id"])
    if merged.get("enable") and (
        loaded is None or loaded not in manager.provider_insts or _runtime_drift(loaded, merged)
    ):
        raise AgyError("HOST", "重新加载后实例与有效配置仍不匹配。")


def inspect_acp_provider(
    manager,
    config: dict,
    settings,
    *,
    route: dict | None = None,
    source_ids: set[str] | None = None,
) -> dict:
    """按合并后的配置计算 ACP 实例状态与漂移诊断。"""
    merged = manager.get_merged_provider_config(config)
    provider_id = config.get("id")
    model = str(
        merged.get("model")
        or (merged.get("model_config") or {}).get("model")
        or ""
    )
    enabled = bool(merged.get("enable"))
    extra = merged.get("custom_extra_body")
    extra_dict = extra if isinstance(extra, dict) else {}
    raw_effort = extra_dict.get("agy_thought_level", "default")
    raw_mode = extra_dict.get("agy_tools_mode", "inherit")

    errors: list[str] = []
    if not isinstance(raw_effort, str) or raw_effort not in VALID_THOUGHT_LEVELS:
        errors.append("INVALID_THOUGHT_LEVEL")
        thought_level = "invalid"
        effective_thought = settings.thought_level
    else:
        thought_level = raw_effort
        effective_thought = (
            settings.thought_level if thought_level == "default" else thought_level
        )

    if not isinstance(raw_mode, str) or raw_mode not in VALID_TOOLS_MODES:
        errors.append("INVALID_TOOLS_MODE")
        tools_mode = "invalid"
        effective_tools = False
        safe_mode = "inherit"
    else:
        tools_mode = raw_mode
        effective_tools = bool(settings.enable_tools and tools_mode != "chat")
        safe_mode = tools_mode

    raw_modalities = merged.get("modalities")
    modalities = (
        [item for item in raw_modalities if isinstance(item, str)]
        if isinstance(raw_modalities, list)
        else []
    )
    if "audio" in modalities:
        errors.append("UNSUPPORTED_AUDIO_MODALITY")
    expected_modalities = compute_acp_modalities(settings, safe_mode)
    if set(modalities) != set(expected_modalities) or len(modalities) != len(expected_modalities):
        errors.append("MODALITIES_DRIFT")

    if source_ids is not None and merged.get("provider_source_id") not in source_ids:
        errors.append("MISSING_SOURCE")

    inst_map = getattr(manager, "inst_map", {}) or {}
    provider_insts = getattr(manager, "provider_insts", []) or []
    loaded = inst_map.get(provider_id)
    runtime_active = loaded is not None and loaded in provider_insts
    if runtime_active and _runtime_drift(loaded, merged):
        errors.append("RUNTIME_CONFIG_DRIFT")

    route_info = route or {}
    primary_id = route_info.get("configured_primary_id")
    fallbacks = route_info.get("explicit_fallback_ids") or []
    return {
        "id": provider_id,
        "model": model,
        "enabled": enabled,
        "thought_level": thought_level,
        "effective_thought": effective_thought,
        "tools_mode": tools_mode,
        "effective_tools": effective_tools,
        "modalities": modalities,
        "expected_modalities": expected_modalities,
        "is_default": bool(primary_id and provider_id == primary_id),
        "in_fallback": provider_id in fallbacks,
        "runtime_active": runtime_active,
        "provider_source_id": merged.get("provider_source_id"),
        "config_drifted": bool(errors),
        "config_errors": errors,
    }


def _merged_enabled(manager, row: dict | None) -> bool:
    if row is None:
        return False
    return bool(manager.get_merged_provider_config(row).get("enable"))


def _runner_config(config):
    """Use the host's authoritative schema, including for non-default profiles."""
    if "agent" in config:
        agent = config["agent"]
        if not isinstance(agent, dict):
            raise AgyError("CONFIG", "宿主 agent 配置必须为对象。")
        return agent.get("runtime"), agent.get("runtime") == "astrbot", agent.get("config", {})
    runner = config.get("agent_runner", {})
    return runner.get("runner_type"), runner.get("runner_type") == "local", runner.get("config", {})


def sync_current_provider_pointer(manager) -> bool:
    """插件热重载后，将内存指针 curr_provider_inst 对齐到当前配置主模型。"""
    try:
        _, local, runner = _runner_config(manager.acm.default_conf)
        if not local:
            return False
        primary_id = runner.get("model", {}).get("provider_id")
        if not isinstance(primary_id, str) or not primary_id:
            return False
        inst = (getattr(manager, "inst_map", None) or {}).get(primary_id)
        insts = getattr(manager, "provider_insts", None) or []
        if inst is None or inst not in insts:
            return False
        manager.curr_provider_inst = inst
        if hasattr(manager, "default_chat_provider_id"):
            manager.default_chat_provider_id = primary_id
        return True
    except (AgyError, AttributeError, KeyError, TypeError):
        return False


def dashboard_admin(manager, username):
    try:
        admin = manager.acm.default_conf["dashboard"]["username"]
    except (AttributeError, KeyError, TypeError):
        return False
    return (isinstance(username, str) and bool(username)
            and not username.startswith("api_key:") and username == admin)


def _row(manager, provider_id):
    matches = [row for row in manager.acm.default_conf["provider"]
               if isinstance(row, dict) and row.get("id") == provider_id]
    return matches[0] if len(matches) == 1 else None


def _acp_row(manager, provider_id):
    row = _row(manager, provider_id)
    if row is None or manager.get_merged_provider_config(row).get("type") != "agy_acp":
        raise AgyError("CONFIG", "请选择现有的唯一 ACP 实例 ID。")
    return row


def _resolve(manager):
    from astrbot.core.provider.entities import ProviderType

    if "agent" in manager.acm.default_conf:
        return manager._resolve_using_provider(ProviderType.CHAT_COMPLETION, None)
    return manager._resolve_using_provider(ProviderType.CHAT_COMPLETION, None, None)


def routing_snapshot(manager):
    from .telemetry import last_service_observation

    result = {
        "scope": "global", "configured_primary_id": None, "primary_exists": None,
        "primary_enabled": None, "resolved_primary_id": None, "is_acp": None,
        "resolution_reason": "unknown", "explicit_fallback_ids": [], "invalid_fallback_ids": [],
        "non_default_profile_overrides": None,
        **last_service_observation(),
    }
    try:
        kind, local, runner = _runner_config(manager.acm.default_conf)
        if not kind:
            return result
        if not local:
            result["resolution_reason"] = "non_local_runner"
            return result
        model = runner["model"]
        primary = model.get("provider_id") or None
        fallbacks = model.get("fallback_provider_ids", [])
        if (primary is not None and not isinstance(primary, str)
                or not isinstance(fallbacks, list) or not all(isinstance(i, str) for i in fallbacks)):
            return result
        row = _row(manager, primary) if primary else None
        result.update(configured_primary_id=primary, primary_exists=row is not None,
                      primary_enabled=_merged_enabled(manager, row) if row is not None else None,
                      explicit_fallback_ids=list(fallbacks))
        for fid in fallbacks:
            cfg = _row(manager, fid)
            if not cfg or not _merged_enabled(manager, cfg) or manager.inst_map.get(fid) not in manager.provider_insts:
                result["invalid_fallback_ids"].append(fid)
        profiles = getattr(manager.acm, "confs", None)
        if isinstance(profiles, dict):
            overrides = 0
            for prof in profiles.values():
                if not isinstance(prof, dict):
                    return result
                if prof is manager.acm.default_conf:
                    continue
                _, local_profile, prof_runner = _runner_config(prof)
                if local_profile:
                    prof_pid = prof_runner.get("model", {}).get("provider_id") or None
                    if prof_pid != primary:
                        overrides += 1
            result["non_default_profile_overrides"] = overrides
        inst = _resolve(manager)
        if inst is None:
            result["resolution_reason"] = "missing_primary"
        else:
            actual = inst.provider_config["id"]
            actual_row = _row(manager, actual)
            adapter_type = inst.provider_config.get("type")
            if not adapter_type and actual_row is not None:
                adapter_type = manager.get_merged_provider_config(actual_row).get("type")
            result.update(resolved_primary_id=actual,
                          resolution_reason="configured_primary" if primary == actual else "implicit_first_provider",
                          is_acp=adapter_type == "agy_acp" if adapter_type else None)
    except (AgyError, AttributeError, KeyError, TypeError, ValueError, ImportError):
        pass
    return result


async def _select_locked(manager, provider_id, *, acp_only=True):
    from astrbot.core.provider.entities import ProviderType

    config = manager.acm.default_conf
    row = _acp_row(manager, provider_id) if acp_only else _row(manager, provider_id)
    if row is None:
        raise AgyError("CONFIG", "目标实例不存在或 ID 不唯一。")
    _, local, runner = _runner_config(config)
    if not local:
        raise AgyError("ROUTE_MISMATCH", "当前全局 runner 无法选择本地聊天模型。")
    model = runner["model"]
    target = manager.inst_map.get(provider_id)
    is_acp = manager.get_merged_provider_config(row).get("type") == "agy_acp"
    if (not _merged_enabled(manager, row) or target is None or target not in manager.provider_insts
            or target.provider_config.get("id") != provider_id
            or (acp_only and not is_acp)
            or (acp_only and target.provider_config.get("type", "agy_acp") != "agy_acp")):
        raise AgyError("ROUTE_MISMATCH", "目标 ACP 实例尚未启用并加载。" if acp_only else "目标替代实例尚未启用并加载。")
    previous = model.get("provider_id")
    had_previous = "provider_id" in model
    previous_inst = manager.curr_provider_inst
    previous_default = getattr(manager, "default_chat_provider_id", None)

    def verify():
        _, local, live = _runner_config(manager.acm.get_conf(None))
        if (not local
                or live["model"].get("provider_id") != provider_id
                or _resolve(manager) is not target):
            raise AgyError("ROUTE_MISMATCH", "全局主 ID 或宿主解析结果未匹配目标实例。")

    try:
        model["provider_id"] = provider_id
        config.save_config()
        verify()
        await manager.set_provider(provider_id, ProviderType.CHAT_COMPLETION)
        if manager.curr_provider_inst is not target:
            raise AgyError("HOST", "宿主未同步全局聊天模型偏好。")
        verify()
        if hasattr(manager, "default_chat_provider_id"):
            manager.default_chat_provider_id = provider_id
    except BaseException:
        if had_previous:
            model["provider_id"] = previous
        else:
            model.pop("provider_id", None)
        try:
            config.save_config()
        finally:
            if manager.curr_provider_inst is not previous_inst:
                if previous_inst is None:
                    manager.curr_provider_inst = None
                else:
                    await manager.set_provider(previous_inst.provider_config["id"], ProviderType.CHAT_COMPLETION)
            if hasattr(manager, "default_chat_provider_id"):
                manager.default_chat_provider_id = previous_default
        raise


async def select_default(manager, provider_id):
    try:
        async with manager.resource_lock:
            await _select_locked(manager, provider_id)
    except AgyError:
        raise
    except Exception:
        raise AgyError("HOST", "宿主保存或回读失败，请核对全局主模型和实例状态。") from None


class OverrideObservations:
    """Bounded counts from native change notifications; old preferences remain unknown."""

    def __init__(self):
        self.secret = secrets.token_bytes(32)
        self.rows = OrderedDict()

    def changed(self, provider_id, provider_type, umo):
        if isinstance(umo, str) and umo and getattr(provider_type, "value", "") == "chat_completion":
            tag = hmac.digest(self.secret, umo.encode(), hashlib.sha256)
            self.rows[tag] = provider_id
            self.rows.move_to_end(tag)
            if len(self.rows) > 1024:
                self.rows.popitem(last=False)


def _aux_refs(config, target):
    count = 0
    if isinstance(config, list):
        return sum(_aux_refs(item, target) for item in config if isinstance(item, (list, dict)))
    if isinstance(config, dict):
        for key, value in config.items():
            if key in {"provider_id", "fallback_provider_ids"} or key.endswith(("_provider_id", "_provider_ids")):
                count += int(value == target or isinstance(value, list) and target in value)
            elif isinstance(value, (list, dict)):
                count += _aux_refs(value, target)
    return count


def _replacement_candidates(manager, exclude_id: str) -> list[dict]:
    """列出可接替全局默认的已启用且已加载聊天模型。"""
    candidates = []
    inst_map = getattr(manager, "inst_map", {}) or {}
    insts = getattr(manager, "provider_insts", []) or []
    for row in list(manager.acm.default_conf.get("provider", [])):
        if not isinstance(row, dict):
            continue
        pid = row.get("id")
        if not pid or pid == exclude_id:
            continue
        merged = manager.get_merged_provider_config(row)
        if merged.get("provider_type", "chat_completion") != "chat_completion":
            continue
        if not merged.get("enable"):
            continue
        loaded = inst_map.get(pid)
        if loaded is None or loaded not in insts:
            continue
        extra = merged.get("custom_extra_body") if isinstance(merged.get("custom_extra_body"), dict) else {}
        candidates.append({
            "id": pid,
            "model": str(merged.get("model") or (merged.get("model_config") or {}).get("model") or pid),
            "is_acp": merged.get("type") == "agy_acp",
            "thought_level": extra.get("agy_thought_level", "default") if merged.get("type") == "agy_acp" else None,
            "tools_mode": extra.get("agy_tools_mode", "inherit") if merged.get("type") == "agy_acp" else None,
        })
    return candidates


def provider_impact(manager, provider_id, observations):
    row = _acp_row(manager, provider_id)
    conf = manager.acm.default_conf
    profiles = getattr(manager.acm, "confs", None)
    configs = [conf]
    if isinstance(profiles, dict):
        configs.extend(c for c in profiles.values() if isinstance(c, dict) and c is not conf)
    hits = {"global_primary": 0, "profile_primary": 0, "primary": 0, "fallback": 0, "auxiliary": 0}
    for config in configs:
        _, _, runner = _runner_config(config)
        model = runner.get("model", {})
        primary = int(model.get("provider_id") == provider_id)
        fallback = int(provider_id in (model.get("fallback_provider_ids") or []))
        hits["global_primary" if config is conf else "profile_primary"] += primary
        hits["primary"] += primary
        hits["fallback"] += fallback
        hits["auxiliary"] += _aux_refs(runner, provider_id) - primary - fallback
        for key, section in config.items():
            if key.startswith("provider_") and key.endswith("_settings") or key == "provider_settings":
                hits["auxiliary"] += _aux_refs(section, provider_id)
    hits["observed_session_overrides"] = sum(v == provider_id for v in observations.rows.values())
    route = routing_snapshot(manager)
    hits["global_resolved"] = (route["resolved_primary_id"] == provider_id
                               if route["resolution_reason"] not in {"unknown", "non_local_runner"} else None)
    requires_migration = bool(hits["global_primary"] or hits["global_resolved"])
    if hits["profile_primary"]:
        block_reason = "profile_primary"
    elif requires_migration:
        block_reason = "requires_migration"
    elif any(hits.values()):
        block_reason = "referenced"
    else:
        block_reason = "incomplete_scan"
    return {
        "provider_id": provider_id, "enabled": _merged_enabled(manager, row),
        "references": hits, "profiles_scanned": len(configs),
        "non_default_profile_overrides": route["non_default_profile_overrides"],
        "session_scan": "unknown", "auxiliary_scan": "known_config_fields",
        "requires_migration": requires_migration,
        "replacement_candidates": _replacement_candidates(manager, provider_id),
        "can_delete": not (requires_migration or hits["profile_primary"]), "can_disable": not (requires_migration or hits["profile_primary"]),
        "can_confirm_offboard": not hits["profile_primary"],
        "block_reason": block_reason,
    }


async def enable_provider(
    manager,
    provider_id,
    *,
    expected=None,
    use_default=False,
    modalities=None,
    before_write=None,
):
    """在单把宿主锁内完成 ACP 实例启用与可选的默认路由切换。"""
    try:
        async with manager.resource_lock:
            if before_write is not None:
                before_write()
            config = manager.acm.default_conf
            row = _acp_row(manager, provider_id)
            if expected is not None and row != expected:
                raise AgyError("ROUTE_MISMATCH", "实例配置已变化，请刷新并重新选择。")
            old = deepcopy(row)
            loaded = manager.inst_map.get(provider_id)
            if loaded is not None and loaded.provider_config.get("type", "agy_acp") != "agy_acp":
                raise AgyError("ROUTE_MISMATCH", "已加载实例与 ACP 配置不匹配。")
            sync_mod = modalities is not None and row.get("modalities") != list(modalities)
            reload_needed = not _merged_enabled(manager, row) or loaded not in manager.provider_insts or sync_mod
            if loaded in manager.provider_insts:
                reload_needed |= _runtime_drift(loaded, manager.get_merged_provider_config(row))
            previous_inst = manager.curr_provider_inst
            route_state = _capture_route_state(manager, {provider_id}) if reload_needed else None
            try:
                if reload_needed:
                    row["enable"] = True
                    if modalities is not None:
                        row["modalities"] = list(modalities)
                    config.save_config()
                    await manager.reload(row)
                    _restore_route_state(manager, route_state, verify=not use_default)
                    _verify_loaded(manager, row)
                elif expected is not None:
                    # 之前原生创建未落盘时，显式重新保存一次配置。
                    config.save_config()
                if use_default:
                    await _select_locked(manager, provider_id)
            except BaseException:
                if reload_needed:
                    row.clear()
                    row.update(old)
                    config.save_config()
                    if loaded is None:
                        async with manager.reload_lock:
                            await manager.terminate_provider(provider_id)
                    else:
                        await manager.reload(row)
                    _restore_route_state(manager, route_state, verify=False)
                    if previous_inst is None or previous_inst in manager.provider_insts:
                        manager.curr_provider_inst = previous_inst
                raise
    except AgyError:
        raise
    except Exception:
        raise AgyError("HOST", "宿主保存或加载失败，请核对实例和路由。") from None


@asynccontextmanager
async def _prepare_offboard_locked(manager, provider_id, migrate_default_to, force_confirm, observations):
    """先检查全部引用，再在宿主资源锁内统一提交或恢复下线操作。"""
    from astrbot.core.provider.entities import ProviderType

    impact = provider_impact(manager, provider_id, observations)
    refs = impact["references"]
    primary = impact["requires_migration"]
    if refs["profile_primary"]:
        raise AgyError("REFERENCE_BLOCKED", "请先调整对应非默认 profile 的主模型引用。")
    if type(force_confirm) is not bool:
        raise AgyError("CONFIG", "确认标记必须为布尔值。")
    if primary:
        if migrate_default_to == provider_id:
            raise AgyError("CONFIG", "不能迁移到正在下线的实例。")
        if migrate_default_to == "" and force_confirm:
            pass
        elif not isinstance(migrate_default_to, str) or not migrate_default_to:
            raise AgyError("REFERENCE_BLOCKED", "请先选择替代默认模型。")
        elif migrate_default_to not in {c["id"] for c in impact["replacement_candidates"]}:
            raise AgyError("CONFIG", "替代实例必须是已启用并加载的聊天模型。")
    if not force_confirm and (
        not primary or refs["fallback"] or refs["auxiliary"] or refs["observed_session_overrides"]
    ):
        raise AgyError("REFERENCE_BLOCKED", "请查看备用链、辅助配置及会话影响并确认操作。")

    config = manager.acm.default_conf
    _, local, runner = _runner_config(config)
    model = runner.get("model", {}) if local else {}
    previous_model = deepcopy(model)
    previous_inst = manager.curr_provider_inst
    previous_default = getattr(manager, "default_chat_provider_id", None)
    providers = config["provider"]
    row = _acp_row(manager, provider_id)
    index, old = providers.index(row), deepcopy(row)
    loaded = manager.inst_map.get(provider_id)
    old_position = manager.provider_insts.index(loaded) if loaded in manager.provider_insts else None

    # 选择自身负责其校验与失败恢复。成功后，后续所有写入共享下方回滚边界。
    if primary and migrate_default_to:
        await _select_locked(manager, migrate_default_to, acp_only=False)
    try:
        if primary and migrate_default_to == "":
            model.pop("provider_id", None)
            if hasattr(manager, "default_chat_provider_id"):
                manager.default_chat_provider_id = ""
        if force_confirm and isinstance(model.get("fallback_provider_ids"), list):
            model["fallback_provider_ids"] = [fid for fid in model["fallback_provider_ids"] if fid != provider_id]
        yield row
    except BaseException:
        model.clear()
        model.update(previous_model)
        row.clear()
        row.update(old)
        if row not in providers:
            providers.insert(index, row)
        manager.providers_config = providers
        try:
            config.save_config()
        finally:
            try:
                if old_position is not None:
                    await manager.reload(row)
                    restored = manager.inst_map[provider_id]
                    manager.provider_insts.remove(restored)
                    manager.provider_insts.insert(old_position, restored)
                elif provider_id in manager.inst_map:
                    await manager.terminate_provider(provider_id)
            finally:
                if hasattr(manager, "default_chat_provider_id"):
                    manager.default_chat_provider_id = previous_default
                if previous_inst is None:
                    manager.curr_provider_inst = None
                else:
                    prev_id = previous_inst.provider_config["id"]
                    await manager.set_provider(prev_id, ProviderType.CHAT_COMPLETION)
        raise


async def disable_provider(manager, provider_id, *, migrate_default_to=None, force_confirm=False, observations=None):
    try:
        async with manager.resource_lock, _prepare_offboard_locked(
            manager, provider_id, migrate_default_to, force_confirm, observations or OverrideObservations()
        ) as row:
            row["enable"] = False
            manager.acm.default_conf.save_config()
            await manager.reload(row)
            if manager.inst_map.get(provider_id) is not None:
                raise AgyError("HOST", "宿主仍加载已停用实例。")
    except AgyError:
        raise
    except Exception:
        raise AgyError("HOST", "停用实例失败，请核对宿主配置和默认路由。") from None


async def delete_acp_provider(manager, provider_id, *, migrate_default_to=None, force_confirm=False, observations=None):
    try:
        async with manager.resource_lock, _prepare_offboard_locked(
            manager, provider_id, migrate_default_to, force_confirm, observations or OverrideObservations()
        ) as row:
            config = manager.acm.default_conf
            config["provider"].remove(row)
            config.save_config()
            await manager.terminate_provider(provider_id)
            if manager.inst_map.get(provider_id) is not None:
                raise AgyError("HOST", "宿主仍加载已删除实例。")
            manager.providers_config = config["provider"]
    except AgyError:
        raise
    except Exception:
        raise AgyError("HOST", "删除实例失败，请核对宿主配置和默认路由。") from None


async def update_acp_provider(
    manager,
    provider_id: str,
    *,
    model: str,
    effort: str,
    tools_mode: str,
    settings,
    source_id: str | None = None,
    cli_identity: tuple | None = None,
) -> bool:
    """就地编辑 ACP 实例：严格保留原 provider_id，并重算 modalities 后热重载。"""
    if not isinstance(model, str) or not model.strip() or len(model) > 1024:
        raise AgyError("CONFIG", "模型 ID 无效。")
    if effort not in VALID_THOUGHT_LEVELS:
        raise AgyError("CONFIG", "思考强度应为 default/low/medium/high。")
    if tools_mode not in VALID_TOOLS_MODES:
        raise AgyError("CONFIG", "工具模式应为 inherit/chat/tools。")
    try:
        async with manager.resource_lock:
            if cli_identity is not None and configured_binary_identity(settings) != cli_identity:
                raise cli_changed()
            config = manager.acm.default_conf
            row = _acp_row(manager, provider_id)
            old = deepcopy(row)
            merged = manager.get_merged_provider_config(row)
            old_model = str(merged.get("model") or (merged.get("model_config") or {}).get("model") or "")
            model_changed = old_model != model
            extra = deepcopy(row.get("custom_extra_body") if isinstance(row.get("custom_extra_body"), dict) else {})
            extra["agy_thought_level"] = effort
            extra["agy_tools_mode"] = tools_mode
            route_state = _capture_route_state(manager, {provider_id})
            try:
                row["model"] = model
                row["custom_extra_body"] = extra
                row["modalities"] = compute_acp_modalities(settings, tools_mode)
                if source_id:
                    sources = config.get("provider_sources") or []
                    source_ids = {s.get("id") for s in sources if isinstance(s, dict) and s.get("id")}
                    if row.get("provider_source_id") not in source_ids:
                        row["provider_source_id"] = source_id
                config.save_config()
                await manager.reload(row)
                _restore_route_state(manager, route_state, verify=True)
                _verify_loaded(manager, row)
                manager.providers_config = config["provider"]
            except BaseException:
                row.clear()
                row.update(old)
                config.save_config()
                await manager.reload(row)
                _restore_route_state(manager, route_state, verify=False)
                raise
            return model_changed
    except AgyError:
        raise
    except Exception:
        raise AgyError("HOST", "更新实例配置失败，请核对宿主配置。") from None


async def repair_acp_providers(
    manager,
    settings,
    *,
    provider_id: str | None = None,
    source_id: str | None = None,
) -> list[str]:
    """一键修复失真配置：清理无效思考/模式/audio 模态，重新对齐全局开关并绑定来源。"""
    repaired_ids: list[str] = []
    try:
        async with manager.resource_lock:
            config = manager.acm.default_conf
            providers = config.get("provider", [])
            sources = config.get("provider_sources") or []
            source_ids = {s.get("id") for s in sources if isinstance(s, dict) and s.get("id")}
            if provider_id is not None:
                targets = [_acp_row(manager, provider_id)]
            else:
                targets = [
                    row for row in providers
                    if isinstance(row, dict)
                    and manager.get_merged_provider_config(row).get("type") == "agy_acp"
                ]
            # 先完整计算所有待修复项并完成路由前置校验，避免中途抛错留下半修改的内存配置。
            plan: list[tuple[dict, dict, dict, list[str], bool]] = []
            for row in targets:
                merged = manager.get_merged_provider_config(row)
                extra = deepcopy(row.get("custom_extra_body") if isinstance(row.get("custom_extra_body"), dict) else {})
                merged_extra = merged.get("custom_extra_body") if isinstance(merged.get("custom_extra_body"), dict) else {}
                raw_effort = extra.get("agy_thought_level", merged_extra.get("agy_thought_level", "default"))
                raw_mode = extra.get("agy_tools_mode", merged_extra.get("agy_tools_mode", "inherit"))
                effort = raw_effort if isinstance(raw_effort, str) and raw_effort in VALID_THOUGHT_LEVELS else "default"
                tools_mode = raw_mode if isinstance(raw_mode, str) and raw_mode in VALID_TOOLS_MODES else "inherit"
                expected_mods = compute_acp_modalities(settings, tools_mode)
                needs_source = bool(source_id and row.get("provider_source_id") not in source_ids)
                loaded = (getattr(manager, "inst_map", None) or {}).get(row.get("id"))
                runtime_drifted = bool(merged.get("enable")) and (
                    loaded not in manager.provider_insts or _runtime_drift(loaded, merged)
                )
                if (
                    extra.get("agy_thought_level") != effort
                    or extra.get("agy_tools_mode") != tools_mode
                    or _safe_modalities(row.get("modalities")) != expected_mods
                    or needs_source
                    or runtime_drifted
                ):
                    extra["agy_thought_level"] = effort
                    extra["agy_tools_mode"] = tools_mode
                    plan.append((row, deepcopy(row), extra, expected_mods, needs_source))
            if not plan:
                return []
            reload_ids = {row["id"] for row, *_ in plan if row.get("id")}
            route_state = _capture_route_state(manager, reload_ids)
            snapshots: list[tuple[dict, dict]] = []
            for row, old, extra, expected_mods, needs_source in plan:
                snapshots.append((row, old))
                row["custom_extra_body"] = extra
                row["modalities"] = expected_mods
                if needs_source:
                    row["provider_source_id"] = source_id
                repaired_ids.append(row["id"])
            try:
                config.save_config()
                for row, _ in snapshots:
                    await manager.reload(row)
                _restore_route_state(manager, route_state, verify=True)
                for row, _ in snapshots:
                    _verify_loaded(manager, row)
                manager.providers_config = providers
            except BaseException:
                for row, old in snapshots:
                    row.clear()
                    row.update(old)
                config.save_config()
                for row, _ in snapshots:
                    await manager.reload(row)
                _restore_route_state(manager, route_state, verify=False)
                raise
            return repaired_ids
    except AgyError:
        raise
    except Exception:
        raise AgyError("HOST", "同步修复配置失败，请核对宿主配置。") from None
