"""会话历史比较、复用决策与上游容量告警文本清洗（纯同步逻辑，无宿主依赖）。"""

import re
from dataclasses import dataclass, field
from typing import NamedTuple

from .messages import ConversationInput, is_plain_assistant

_UNSET = object()
_MAX_HOST_APPEND_MESSAGES = 8
_MAX_HOST_APPEND_BYTES = 16 * 1024

_UPSTREAM_CAPACITY_NOTICE_RE = re.compile(
    r"^⚠\ufe0f?\s+API error \(attempt \d+\): UNAVAILABLE \(code 503\): "
    r"No capacity available for model \S+ on the server$"
)


def strip_upstream_capacity_notices(text: str) -> tuple[str, int]:
    """移除 CLI 输出的 503 容量重试告警行及其周围多余空行。"""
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
    """记录原生会话实际发送窗口的消息哈希与省略数量。"""

    hashes: list[str] = field(default_factory=list)
    omitted_messages: int = 0
    window_hash: str = ""


@dataclass
class ReuseDecision:
    """会话复用判定结果、重建原因列表与历史前缀关系。"""

    reuse: bool
    reasons: list[str]
    history_relation: str  # exact / host_append / host_trim / rewrite / append_gap / unknown


def compare_history(expected: list[str], incoming: list[str]) -> str:
    """将入站宿主历史哈希列表与会话记录的 host_expected 进行前缀对比。"""
    if not expected:
        return "unknown"
    if expected == incoming:
        return "exact"
    if 0 < len(incoming) < len(expected) and expected[-len(incoming) :] == incoming:
        return "host_trim"
    if len(incoming) > len(expected) and incoming[: len(expected)] == expected:
        return "append_gap"
    return "rewrite"


def _can_bridge_host_append(request: ConversationInput, start: int) -> bool:
    messages = request.messages
    if (
        not 1 <= len(messages) - start - 1 <= _MAX_HOST_APPEND_MESSAGES
        or messages[-1].get("role") != "user"
        or request.last_nonplain_assistant >= start
    ):
        return False
    size = 0
    for message in messages[start:-1]:
        if not is_plain_assistant(message):
            return False
        size += len(message["content"].encode())
        if size > _MAX_HOST_APPEND_BYTES:
            return False
    return True


def decide_reuse(
    session,
    request: ConversationInput,
    model: object,
    effort: object,
    snapshot: object | None = None,
    *,
    temporary: bool = False,
    tombstone: object = None,
    allow_builtins: object = _UNSET,
    continuation: bool = False,
    finalizing: bool = False,
    late_tool_result: bool = False,
) -> ReuseDecision:
    """按确定性诊断顺序收集重建原因，桥接复用还须通过当轮报文预算。"""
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
        if broker is not None:
            ledger_near_limit = getattr(broker, "ledger_near_limit", None)
            near_limit = (
                ledger_near_limit(4000) if callable(ledger_near_limit)
                else max(len(getattr(broker, "seen", ())),
                         len(getattr(broker, "read_decisions", ())),
                         len(getattr(broker, "search_seen", ()))) >= 4000
            )
            if near_limit:
                reasons.append("tool_ledger_limit")
        if history_relation == "host_trim":
            reasons.append("history_host_trim")
        elif history_relation == "rewrite":
            reasons.append("history_rewrite")
        elif history_relation == "append_gap":
            if (
                not reasons
                and not tombstone
                and not (continuation or finalizing or late_tool_result)
                and _can_bridge_host_append(request, len(expected))
            ):
                history_relation = "host_append"
            else:
                reasons.append("history_append_gap")
        elif history_relation == "unknown" and not reasons:
            reasons.append("cold_start")

    seen: set[str] = set()
    unique: list[str] = []
    for reason in reasons:
        if reason not in seen:
            seen.add(reason)
            unique.append(reason)
    reuse = not unique and history_relation in {"exact", "host_append"}
    return ReuseDecision(reuse=reuse, reasons=unique, history_relation=history_relation)


def match_persisted_binding(
    record, *, expected_provider_hash, expected_instance_identity, expected_session_key,
    expected_auth_epoch, expected_auth_bridge, expected_cli_identity, expected_cli_version,
    expected_policy_fingerprint, expected_agents_md_hash, now,
) -> str | None:
    """按固定优先级检查磁盘绑定，不访问文件系统。"""
    if record.expires_at <= now:
        return "expired"
    if (record.provider_id_hash != expected_provider_hash
            or record.instance_identity != expected_instance_identity
            or record.session_key != expected_session_key):
        return "identity_mismatch"
    if record.auth_epoch != expected_auth_epoch or record.auth_bridge != expected_auth_bridge:
        return "auth_changed"
    if (not expected_cli_identity or list(expected_cli_identity) != record.cli_identity
            or record.cli_version != expected_cli_version):
        return "cli_changed"
    if record.policy_fingerprint != expected_policy_fingerprint:
        return "policy_changed"
    if record.agents_md_hash != expected_agents_md_hash:
        return "agents_tampered"
    return None


class _PersistedView(NamedTuple):
    host_expected: list[str]
    system_hash: str
    system_structured: bool
    model: str
    effort: str
    tool_hash: str
    allow_builtins: bool
    client: object
    broker: None = None


class _AvailableClient:
    alive = True


def check_persisted_reuse(
    record, request, model, effort, snapshot, *, allow_builtins=False, tombstone=None,
) -> ReuseDecision:
    """仅替代已退出的客户端，历史、工具和上下文沿用在线判定。"""
    view = _PersistedView(
        record.host_expected, record.system_hash, record.system_structured, record.model,
        record.effort, record.tool_hash, record.allow_builtins, _AvailableClient(),
    )
    return decide_reuse(
        view, request, model, effort, snapshot,
        allow_builtins=allow_builtins, tombstone=tombstone,
    )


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
    continuation: bool = False,
    finalizing: bool = False,
    late_tool_result: bool = False,
) -> list[str]:
    """只返回命中的重建原因，未指定的上下文维度不参与比较。"""
    return decide_reuse(
        session, request, model, effort, snapshot,
        temporary=temporary, tombstone=tombstone, allow_builtins=allow_builtins,
        continuation=continuation, finalizing=finalizing, late_tool_result=late_tool_result,
    ).reasons
