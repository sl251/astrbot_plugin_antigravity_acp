"""AGY 1.6.1 脱敏实测协议样本与权限拒绝防重试回归测试（Issue #123）。"""

import asyncio
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401 —— 安装离线宿主日志替身。
from agy_provider.builtin_tools import BuiltinDenied
from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.messages import normalize
from agy_provider.sessions import Runtime
from agy_provider.tools import ToolBroker, ToolSnapshot
from agy_provider.transport import AcpClient, Event
from tests.test_tools_mode import _load_provider_module

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_tool_set():
    """构造与实机取证一致的两个无副作用合成工具。"""
    echo_tool = SimpleNamespace(
        name="echo_probe",
        description="回显输入文本",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        active=True,
    )
    ping_tool = SimpleNamespace(
        name="ping_probe",
        description="无参探测工具",
        parameters={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        active=True,
    )
    return SimpleNamespace(tools=[echo_tool, ping_tool])


class Agy161ProtocolTests(unittest.IsolatedAsyncioTestCase):
    """覆盖 AGY 1.6.1 实测捕获的 MCP 握手、调用形态及安全边界。"""

    def _new_active_pair(self, *, session_id="s-161", eager=()):
        settings = Settings(enable_tools=True, auth_bridge=False, eager_mcp_tools=eager)
        snapshot = ToolSnapshot(_make_tool_set())
        broker = ToolBroker(snapshot, settings)
        broker.session_id = session_id
        broker.turn_active = True
        client = AcpClient(settings)
        client.proc = SimpleNamespace(returncode=None)
        client.session_id = session_id
        client.active = True
        client.prompt_deadline = asyncio.get_running_loop().time() + 60
        client.tool_broker = broker
        client._write = AsyncMock()
        broker.client = client
        return client, broker

    async def test_mcp_bridge_rejects_server_discover_then_completes_initialize(self):
        """AGY 1.6.1 会先发送 server/discover（2026-07-28），收到 -32601 后回退到 initialize。"""
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "server/discover",
                "params": {
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    }
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"roots": {"listChanged": True}},
                    "clientInfo": {"name": "antigravity-client", "version": "v1.0.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        ]
        stdin_bytes = b"".join(
            (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
            for item in messages
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-S",
            str(REPO_ROOT / "agy_provider" / "mcp_bridge.py"),
            "unused-endpoint",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=10)
        self.assertEqual(proc.returncode, 0, stderr.decode("utf-8", errors="replace"))
        replies = [json.loads(line) for line in stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0]["id"], 1)
        self.assertEqual(replies[0]["error"]["code"], -32601)
        self.assertEqual(replies[1]["id"], 2)
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "astrbot")

    async def test_lazy_call_mcp_tool_shape_end_to_end(self):
        """复现 AGY 1.6.1 懒加载 call_mcp_tool（含无参 ping_probe 的空对象参数）。"""
        client, broker = self._new_active_pair()
        cases = (
            ("call_echo", "echo_probe", {"text": "HELLO_123"}, "MCP Tool echo_probe"),
            ("call_ping", "ping_probe", {}, "MCP Tool ping_probe"),
        )
        for call_id, tool_name, arguments, title in cases:
            with self.subTest(tool=tool_name):
                wrapped_payload = {
                    "ServerName": "astrbot",
                    "ToolName": tool_name,
                    "Arguments": arguments,
                }
                client._on_update({
                    "sessionId": "s-161",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": call_id,
                        "name": "call_mcp_tool",
                        "args": wrapped_payload,
                        "status": "in_progress",
                        "kind": "execute",
                        "title": title,
                        "rawInput": wrapped_payload,
                    },
                })
                client._on_update({
                    "sessionId": "s-161",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": call_id,
                        "name": "call_mcp_tool",
                        "args": wrapped_payload,
                        "status": "pending",
                        "kind": "execute",
                        "title": title,
                        "rawInput": wrapped_payload,
                    },
                })
                await client._reject_request({
                    "id": f"perm-{call_id}",
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": "s-161",
                        "toolCall": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": call_id,
                            "name": "call_mcp_tool",
                            "args": wrapped_payload,
                            "status": "pending",
                            "kind": "execute",
                            "title": title,
                            "rawInput": wrapped_payload,
                        },
                        "options": [
                            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                        ],
                    },
                })
                reply = client._write.call_args.args[0]
                self.assertEqual(
                    reply["result"],
                    {"outcome": {"outcome": "selected", "optionId": "allow"}},
                )

                dispatch = asyncio.create_task(
                    broker.dispatch({
                        "jsonrpc": "2.0",
                        "id": f"mcp-{call_id}",
                        "method": "tools/call",
                        "params": {
                            "name": tool_name,
                            "arguments": arguments,
                            "_meta": {
                                "antigravity.google/conversation_id": "s-161",
                                "antigravity.google/root_conversation_id": "s-161",
                            },
                        },
                    })
                )
                pending = await asyncio.wait_for(broker.ready.get(), timeout=2)
                self.assertEqual(pending.name, tool_name)
                self.assertEqual(pending.arguments, arguments)
                broker.handoff(pending, client)
                broker.resolve(pending.id, "ok")
                result = await asyncio.wait_for(dispatch, timeout=2)
                self.assertFalse(result["isError"])

    async def test_eager_direct_mcp_shape_with_tool_summary_end_to_end(self):
        """复现 AGY 1.6.1 提前加载直调形态（kind=other 且含 toolSummary）。"""
        client, broker = self._new_active_pair(eager=("*",))
        listed = await broker.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        for item in listed["tools"]:
            self.assertEqual(item.get("_meta"), {"antigravity/alwaysLoad": True})

        cases = (
            (
                "direct_echo",
                "echo_probe",
                {"text": "EAGER_456", "toolSummary": "Echo probe test"},
                {"text": "EAGER_456"},
            ),
            (
                "direct_ping",
                "ping_probe",
                {"toolSummary": "Ping probe test"},
                {},
            ),
        )
        for call_id, tool_name, wire_args, mcp_args in cases:
            with self.subTest(tool=tool_name):
                full_name = f"mcp_astrbot_{tool_name}"
                client._on_update({
                    "sessionId": "s-161",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": call_id,
                        "name": full_name,
                        "args": wire_args,
                        "status": "in_progress",
                        "kind": "other",
                        "title": f"Run {full_name}",
                        "rawInput": wire_args,
                    },
                })
                await client._reject_request({
                    "id": f"perm-{call_id}",
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": "s-161",
                        "toolCall": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": call_id,
                            "name": full_name,
                            "args": wire_args,
                            "status": "pending",
                            "kind": "other",
                            "title": f"Run {full_name}",
                            "rawInput": wire_args,
                        },
                        "options": [
                            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                        ],
                    },
                })
                reply = client._write.call_args.args[0]
                self.assertEqual(
                    reply["result"],
                    {"outcome": {"outcome": "selected", "optionId": "allow"}},
                )

                dispatch = asyncio.create_task(
                    broker.dispatch({
                        "jsonrpc": "2.0",
                        "id": f"mcp-{call_id}",
                        "method": "tools/call",
                        "params": {
                            "name": tool_name,
                            "arguments": mcp_args,
                            "_meta": {
                                "antigravity.google/conversation_id": "s-161",
                                "antigravity.google/root_conversation_id": "s-161",
                            },
                        },
                    })
                )
                pending = await asyncio.wait_for(broker.ready.get(), timeout=2)
                self.assertEqual(pending.name, tool_name)
                self.assertEqual(pending.arguments, mcp_args)
                broker.handoff(pending, client)
                broker.resolve(pending.id, "ok")
                result = await asyncio.wait_for(dispatch, timeout=2)
                self.assertFalse(result["isError"])

    async def test_rejects_missing_name_and_suffixed_server_name(self):
        """禁止放宽授权去接受缺 name 或带随机十六进制后缀的 ServerName。"""
        client, broker = self._new_active_pair()
        options = [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
        ]
        # 先写入一条正常观察记录，确保拒绝原因不是“缺少观察”而是字段不合规。
        valid_payload = {
            "ServerName": "astrbot",
            "ToolName": "echo_probe",
            "Arguments": {"text": "SAFE"},
        }
        broker.observe({
            "sessionUpdate": "tool_call",
            "toolCallId": "c-missing-name",
            "name": "call_mcp_tool",
            "args": valid_payload,
            "status": "pending",
            "kind": "execute",
            "rawInput": valid_payload,
        })
        await client._reject_request({
            "id": "perm-missing-name",
            "method": "session/request_permission",
            "params": {
                "sessionId": "s-161",
                "toolCall": {
                    "toolCallId": "c-missing-name",
                    "status": "pending",
                    "kind": "execute",
                    "title": "MCP Tool echo_probe",
                    "rawInput": valid_payload,
                },
                "options": options,
            },
        })
        self.assertEqual(client._write.call_args.args[0]["result"], {"outcome": {"outcome": "cancelled"}})

        # 带 _<8位十六进制> 后缀的服务名在观察和授权阶段都必须被拒绝。
        suffixed_payload = {
            "ServerName": "astrbot_efbc66ac",
            "ToolName": "echo_probe",
            "Arguments": {"text": "SAFE"},
        }
        with self.assertRaises(AgyError) as caught:
            broker.observe({
                "sessionUpdate": "tool_call",
                "toolCallId": "c-suffix",
                "name": "call_mcp_tool",
                "args": suffixed_payload,
                "status": "pending",
                "kind": "execute",
                "rawInput": suffixed_payload,
            })
        self.assertEqual(caught.exception.code, "TOOL_PERMISSION")

        await client._reject_request({
            "id": "perm-suffix",
            "method": "session/request_permission",
            "params": {
                "sessionId": "s-161",
                "toolCall": {
                    "toolCallId": "c-suffix",
                    "name": "call_mcp_tool",
                    "status": "pending",
                    "kind": "execute",
                    "title": "MCP Tool echo_probe",
                    "rawInput": suffixed_payload,
                },
                "options": options,
            },
        })
        self.assertEqual(client._write.call_args.args[0]["result"], {"outcome": {"outcome": "cancelled"}})

    async def test_permission_denial_empty_end_turn_sets_no_retry_and_retires_session(self):
        """权限拒绝后空正文返回 end_turn：零副作用时 no_retry=True 且保留 no_fallback=False。"""
        for with_broker in (False, True):
            with self.subTest(with_broker=with_broker):
                temp = tempfile.TemporaryDirectory(prefix="agy-161-deny-")
                self.addCleanup(temp.cleanup)
                settings = Settings(auth_bridge=False, enable_tools=with_broker)
                runtime = Runtime(settings, Path(temp.name))
                self.addAsyncCleanup(runtime.close)
                client = AcpClient(settings)
                client.proc = SimpleNamespace(returncode=None)
                client.session_id = "s-deny"
                client._write = AsyncMock()
                client.close = AsyncMock()
                broker = ToolBroker(ToolSnapshot(None), settings) if with_broker else None
                if broker is not None:
                    broker.close = AsyncMock()
                request = normalize([], "hello", None, None, 1024)

                async def open_session(session, system, snapshot=None, **kwargs):
                    session.client = client
                    session.broker = broker
                    return {}

                async def prompt(method, params, timeout):
                    client.prompt_sent = True
                    await client._reject_request({
                        "id": "perm-deny",
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": "s-deny",
                            "toolCall": {
                                "name": "mcp_astrbot_echo_probe" if with_broker else "future_unregistered_tool",
                                "toolCallId": "c-deny",
                                "status": "pending",
                                "kind": "other" if with_broker else "execute",
                            },
                            "options": [
                                {"optionId": "allow", "kind": "allow_once"},
                                {"optionId": "deny", "kind": "reject_once"},
                            ],
                        },
                    })
                    return {"stopReason": "end_turn", "usage": {"inputTokens": 12, "outputTokens": 0}}

                client.request = AsyncMock(side_effect=prompt)
                with patch.object(runtime, "open", side_effect=open_session), patch(
                    "agy_provider.sessions.select", AsyncMock()
                ):
                    with self.assertRaises(AgyError) as caught:
                        async for _ in runtime.stream(
                            request, "session-key", "test-model", "default",
                            provider_id="provider", request_fingerprint="fp",
                        ):
                            pass

                self.assertEqual(caught.exception.code, "TOOL_PERMISSION")
                self.assertTrue(caught.exception.no_retry)
                self.assertFalse(caught.exception.no_fallback)
                self.assertNotIn("session-key", runtime.sessions)
                check = await runtime.failure_guard.check(
                    ("provider", "test-model"), "fp", session_key="session-key"
                )
                self.assertTrue(check.allowed)

    async def test_provider_upgrades_permission_denial_after_output_to_no_fallback(self):
        """已输出可见正文后发生权限拒绝空 end_turn，必须升级为 no_retry=True 且 no_fallback=True。"""
        temp = tempfile.TemporaryDirectory(prefix="agy-161-provider-")
        self.addCleanup(temp.cleanup)
        stubs = _load_provider_module(Path(temp.name))
        with patch.dict(sys.modules, stubs):
            sys.modules.pop("agy_provider.provider", None)
            mod = importlib.import_module("agy_provider.provider")
            mod.configure(Settings(enable_tools=False, auth_bridge=False))
            self.addCleanup(mod.configure, Settings())
            provider = mod.AgyProvider({"id": "p-161", "model": "gemini-test"}, {})
            self.addAsyncCleanup(provider.terminate)

            async def emit_then_deny(*args, **kwargs):
                yield Event("text", "部分正文")
                raise AgyError("TOOL_PERMISSION", "拒绝", no_retry=True)

            with patch.object(provider.runtime, "stream", side_effect=emit_then_deny):
                with self.assertRaises(AgyError) as caught:
                    await provider.text_chat(prompt="hello", session_id="s1")
            self.assertEqual(caught.exception.code, "TOOL_PERMISSION")
            self.assertTrue(caught.exception.no_retry)
            self.assertTrue(caught.exception.no_fallback)
        sys.modules.pop("agy_provider.provider", None)

    def test_chat_mode_run_command_notification_aborts_immediately(self):
        """纯聊天无 MCP 模式下收到 AGY 1.6.1 run_command 通知即刻中止，不等权限请求。"""
        client = AcpClient(Settings(enable_tools=False, auth_bridge=False))
        client.active = True
        client.session_id = "s-chat"
        with self.assertRaises(BuiltinDenied) as caught:
            client._on_update({
                "sessionId": "s-chat",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_cmd",
                    "name": "run_command",
                    "args": {"CommandLine": "echo PROBE_CMD", "WaitMsBeforeAsync": 5000},
                    "status": "in_progress",
                    "kind": "execute",
                    "title": "echo PROBE_CMD",
                    "rawInput": {"CommandLine": "echo PROBE_CMD", "WaitMsBeforeAsync": 5000},
                },
            })
        self.assertEqual(caught.exception.code, "TOOLS_DISABLED")
        self.assertTrue(caught.exception.no_retry)
        self.assertTrue(caught.exception.no_fallback)


if __name__ == "__main__":
    unittest.main()
