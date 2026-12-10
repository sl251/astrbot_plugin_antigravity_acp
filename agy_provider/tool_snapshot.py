"""宿主工具目录快照、预算常量与结果字节核算（纯同步逻辑，无宿主或异步依赖）。"""

import copy
import json
import re

from .errors import AgyError
from .messages import digest
from .tool_schema import (
    _sanitize_for_gemini,
    _safe_diag_token,
    _schema_error,
    validate_json,
    validate_schema,
)

SERVER_NAME = "astrbot"
CALL_MCP_TOOL_NAME = "call_mcp_tool"
FRAME_LIMIT = 1048576
MAX_TOOL_COUNT = 256
# 工具目录属于 tools/list 响应；FRAME_LIMIT 仅约束入站请求帧大小。
MAX_TOOL_SCHEMA_BYTES = 2 * 1024 * 1024
MAX_SESSION_CALLS = 4096


def result_text_bytes(content, attachments, used, limit):
    """校验宿主工具文本及图片标注负载并计算字节占用。"""
    if not isinstance(content, str):
        raise AgyError("TOOL_RESULT", "仅支持宿主文本/JSON文本工具结果。")
    validate_json(content, "TOOL_RESULT")
    size = len(content.encode())
    for part in attachments or ():
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise AgyError("TOOL_RESULT", "工具图片标注无效。")
            validate_json(text, "TOOL_RESULT")
            size += len(text.encode())
    if used + size > limit or len(json.dumps(content, ensure_ascii=False).encode()) > 15 * FRAME_LIMIT:
        raise AgyError("TOOL_RESULT_LIMIT", "工具文本结果超过本轮总字节预算。")
    return size


def _args_key(frame):
    """提取通知或权限请求中的规范化参数摘要并校验一致性。"""
    keys = [digest(frame[k]) for k in ("args", "rawInput") if k in frame]
    if len(set(keys)) > 1:
        raise AgyError("TOOL_PROTOCOL", "工具通知参数不一致。")
    return keys[0] if keys else None


def _safe_diag_name(name: object, index: int) -> str:
    """生成工具跳过诊断使用的脱敏名称。"""
    if not isinstance(name, str) or not name:
        return f"<invalid#{index}>"
    cleaned = _safe_diag_token(name, limit=96)
    if cleaned == "<empty>":
        return f"<blank#{index}>"
    return cleaned


class ToolSnapshot:
    """宿主当前启用 ToolSet 的不可变声明快照与线名/原名映射。"""

    def __init__(self, func_tool=None):
        if func_tool is not None and not isinstance(
            getattr(func_tool, "tools", None), list
        ):
            raise AgyError("TOOL_CONTEXT", "func_tool 必须为完整的宿主 ToolSet。")
        self.tools = []
        self.to_host = {}
        self.to_host_schema = {}
        self.to_wire = {}
        self.skipped = []
        self.skipped_details = []
        for index, tool in enumerate(getattr(func_tool, "tools", [])):
            if not getattr(tool, "active", True):
                continue
            name = getattr(tool, "name", None)
            try:
                # 仅序列化宿主传入的启用工具；函数可能实现 run()/call()，也可能是
                # 仅含 schema 的 skills_like 视图。执行与原工具查找仍归属 AstrBot 执行器。
                if not isinstance(name, str) or not name or name in self.to_wire:
                    raise _schema_error("工具名称为空或重复。", "invalid_or_duplicate_name")
                wire = (
                    name
                    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
                    and not name.startswith("agy_")
                    else "agy_" + digest(name)[:48]
                )
                if wire in self.to_host:
                    raise _schema_error("工具名称映射冲突。", "wire_name_collision")
                schema = copy.deepcopy(tool.parameters)
                if schema is None:
                    schema = {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    }
                validate_schema(schema)
                if schema.get("type") != "object":
                    raise _schema_error("工具根参数必须为 object。", "invalid_root_type")
                wire_schema = _sanitize_for_gemini(copy.deepcopy(schema))
                validate_schema(wire_schema)
            except AgyError as exc:
                self.skipped.append(exc.code)
                self.skipped_details.append({
                    "tool": _safe_diag_name(name, index),
                    "code": exc.code,
                    "reason": getattr(exc, "_diag_reason", "invalid_json_schema"),
                })
                continue
            self.to_host[wire] = name
            self.to_host_schema[wire] = schema
            self.to_wire[name] = wire
            self.tools.append(
                {
                    "name": wire,
                    "description": str(tool.description or ""),
                    "inputSchema": wire_schema,
                }
            )
        self.tools.sort(key=lambda item: item["name"])
        encoded_tools = json.dumps(self.tools, ensure_ascii=False).encode()
        tool_count = len(self.tools)
        schema_bytes = len(encoded_tools) if self.tools else 0
        exceeded = []
        if tool_count > MAX_TOOL_COUNT:
            exceeded.append(f"工具数量 {tool_count} 超过上限 {MAX_TOOL_COUNT}")
        if schema_bytes > MAX_TOOL_SCHEMA_BYTES:
            exceeded.append(
                f"工具声明体积 {schema_bytes} B（约 {schema_bytes / 1024:.1f} KiB）"
                f"超过上限 {MAX_TOOL_SCHEMA_BYTES} B（{MAX_TOOL_SCHEMA_BYTES // 1024} KiB）"
            )
        if exceeded:
            raise AgyError(
                "TOOL_SCHEMA",
                "工具集超过预算：" + "；".join(exceeded) + "。请禁用部分不常用的工具或 MCP 服务后重试。",
            )
        self.schema_bytes = schema_bytes
        # 即使 Gemini 适配后的 schema 相同（如缺失 items 与显式 string items），
        # 只要宿主原始契约不同就必须使会话复用和工具续轮失效。
        self.fingerprint = self._fingerprint(self.tools, self.to_host_schema)

    @staticmethod
    def _fingerprint(tools, host_schemas):
        return digest({"tools": tools, "host_schemas": host_schemas}) if tools else ""

    def check_continuation(self, previous):
        """校验当前活跃工具目录是上一次已接受目录的子集且契约未变。"""
        if self.fingerprint == previous.fingerprint:
            return
        if self.skipped or previous.skipped:
            raise AgyError("TOOL_CONTEXT", "工具续轮包含无法比对的工具声明。")
        if any(previous.to_host.get(wire) != name for wire, name in self.to_host.items()):
            raise AgyError("TOOL_CONTEXT", "工具续轮新增或重新启用了工具。")
        if self.fingerprint != previous.fingerprint:
            tools = [tool for tool in previous.tools if tool["name"] in self.to_host]
            schemas = {wire: previous.to_host_schema[wire] for wire in self.to_host}
            if self.fingerprint != self._fingerprint(tools, schemas):
                raise AgyError("TOOL_CONTEXT", "工具续轮保留的工具定义或参数契约发生变化。")

    def skip_summary(self, max_items: int = 16) -> str:
        """生成用于本地告警日志的安全脱敏诊断摘要，不含参数值或完整描述。"""
        if not self.skipped_details:
            return ", ".join(sorted(set(self.skipped)))
        parts = [
            f"{item['tool']}({item['code']}:{item['reason']})"
            for item in self.skipped_details[:max_items]
        ]
        extra = len(self.skipped_details) - len(parts)
        if extra > 0:
            parts.append(f"等共 {len(self.skipped_details)} 个")
        return "；".join(parts)

    def notification_name(self, name, frame=None):
        """从直调线名或 call_mcp_tool 包装帧中解析并校验授权宿主工具名。"""
        prefix = f"mcp_{SERVER_NAME}_"
        if isinstance(name, str) and name.startswith(prefix):
            return self.to_host.get(name[len(prefix) :])
        if name == CALL_MCP_TOOL_NAME and isinstance(frame, dict):
            payloads = [frame[k] for k in ("args", "rawInput") if k in frame]
            if not payloads:
                return None
            if len(payloads) > 1 and digest(payloads[0]) != digest(payloads[1]):
                return None
            payload = payloads[0]
            if not isinstance(payload, dict):
                return None
            if not set(payload).issubset({"ServerName", "ToolName", "Arguments"}):
                return None
            if payload.get("ServerName") != SERVER_NAME:
                return None
            tool_name = payload.get("ToolName")
            if not isinstance(tool_name, str):
                return None
            arguments = payload.get("Arguments")
            if arguments is not None and not isinstance(arguments, dict):
                return None
            return self.to_host.get(tool_name)
        return None
