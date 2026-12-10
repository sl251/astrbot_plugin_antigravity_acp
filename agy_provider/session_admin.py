"""仅在当前事件循环上解析与退役一代 ACP 会话。"""

import asyncio
import hmac
import re
import struct
from itertools import chain

from .errors import AgyError
from .host_registry import session_admin_instance
from .telemetry import safe_context, safe_model_id


def _signature(runtime, instance_id, scope, payload):
    # 定长载荷在前，scope 与 instance_id 均为本次加载生成的 ASCII 随机标识。
    binding = (b"session-rebuild-v1\0" + payload + scope.encode("ascii")
               + b"\0" + instance_id.encode("ascii"))
    return hmac.digest(runtime.admin_secret, binding, "sha256")


def _issue(runtime, instance_id, scope, generation, now):
    payload = struct.pack("!16sd", bytes.fromhex(generation), now + 60)
    return (payload + _signature(runtime, instance_id, scope, payload)).hex()


def _not_found():
    return AgyError("SESSION_NOT_FOUND", "会话已失效。")


def _generation(runtime, instance_id, scope, handle):
    if not re.fullmatch("[0-9a-f]{112}", handle):
        raise _not_found()
    raw = bytes.fromhex(handle)
    payload, signature = raw[:24], raw[24:]
    if not hmac.compare_digest(signature, _signature(runtime, instance_id, scope, payload)):
        raise _not_found()
    generation, expires = struct.unpack("!16sd", payload)
    if runtime.clock() >= expires:
        raise _not_found()
    return generation.hex()


def _sessions(runtime):
    retiring = ((key, session) for key, (session, _) in runtime.retiring.items())
    return ((key, session) for key, session in chain(runtime.sessions.items(), retiring)
            if not session.temporary)


def _block_code(runtime, key, session):
    if (session.busy or key in runtime.turns or key in runtime.entry_locks
            or key in runtime.retiring or key in runtime.reservations):
        return "BUSY"
    if session.timed_out_tool is not None:
        return "TOOL_RESULT_PENDING"
    if session.finalization_signal is not None:
        return "FINALIZATION_PENDING"
    return None


def session_snapshot(runtime, instance_id, scope):
    now = runtime.clock()
    rows = []
    for key, session in _sessions(runtime):
        block = _block_code(runtime, key, session)
        state = "busy" if block == "BUSY" else "idle"
        if key in runtime.retiring:
            state = "retiring"
            if runtime.retiring[key][1].done():
                state, block = "cleanup_failed", "CLEANUP_PENDING"
        client = session.client
        usable = bool(not session.closing_previous_client and client and client.alive)
        proc = getattr(client, "proc", None) if client is not None else None
        # 子进程尚未退出时仍如实报活；连接可用性单独约束上下文采样。
        alive = bool(
            not session.closing_previous_client
            and client is not None
            and (proc.returncode is None if proc is not None else client.alive)
        )
        usage = getattr(client, "context_usage", None) if usable and session.model else None
        selected = safe_model_id(session.model)
        # 管理行保守隐藏路径形状和纯数字 ID，只展示本代已选择的安全标识。
        if selected and ("/" in selected or selected.isdecimal()):
            selected = None
        selection = getattr(client, "model_selection", None)
        expected_model = selection.model if selection else selected
        confirmed = safe_model_id(getattr(client, "confirmed_model", None))
        negotiated = (confirmed if selected and confirmed and getattr(usage, "model_known", False)
                      and confirmed == expected_model and "/" not in confirmed
                      and not confirmed.isdecimal() else None)
        rows.append({
            "session_tag": session.generation[:10],
            "session_handle": _issue(runtime, instance_id, scope, session.generation, now),
            "state": state, "client_alive": alive, "busy": session.busy,
            "active_tool_turn": key in runtime.turns, "entry_locked": key in runtime.entry_locks,
            "reserved": key in runtime.reservations,
            "timed_out_tool_pending": session.timed_out_tool is not None,
            "finalization_pending": session.finalization_signal is not None,
            "selected_model": selected, "negotiated_model": negotiated,
            "context": safe_context(usage.summary() if usage else {}),
            "completed_turns": session.turn_counter, "reuse_count": max(0, session.turn_counter - 1),
            "idle_seconds": max(0, int(now - session.used_at)) if state == "idle" else None,
            "last_turn": session.last_turn, "can_rebuild": block is None, "block_code": block,
        })
    return rows


async def rebuild_session(service, instance_id, handle):
    instance = session_admin_instance(service.context.provider_manager, instance_id, writing=True)
    runtime = instance.runtime
    async with runtime.pool:
        if service.closed:
            raise AgyError("CLOSED", "插件已停用。")
        current = session_admin_instance(service.context.provider_manager, instance_id, writing=True)
        if current is not instance or current.runtime is not runtime:
            raise _not_found()
        generation = _generation(runtime, instance_id, service.csrf, handle)
        matches = [(key, session) for key, session in _sessions(runtime) if session.generation == generation]
        if len(matches) != 1:
            raise _not_found()
        key, session = matches[0]
        block = _block_code(runtime, key, session)
        if block:
            messages = {"BUSY": "会话正在使用或回收。", "TOOL_RESULT_PENDING": "正在等待工具结果。",
                        "FINALIZATION_PENDING": "正在等待工具收尾。"}
            raise AgyError(block, messages[block])
        # 同一临界区内同步交接所有权。慢清理由 runtime 在锁外持有并执行。
        closer = runtime._retire(key, session, "manual_rebuild")
    try:
        await asyncio.shield(closer)
    except Exception:
        raise AgyError("CLEANUP_PENDING", "清理尚未完成，会话槽保留等待重试。") from None
    return {"state": "retired", "next_open": "on_request"}
