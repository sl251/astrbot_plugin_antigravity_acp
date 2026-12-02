"""PR-B 并发会话池、资源生命周期、ACP 协议与工具防重放及固定种子状态机回归测试。"""

import asyncio
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401
from agy_provider import builtin_tools, process
from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.failure_guard import FailureGuard, ProbeLease
from agy_provider.notices import RetryNoticeGuard
from agy_provider.sessions import Runtime, Session
from agy_provider.telemetry import TelemetryTracker
from agy_provider.tools import PendingCall, ToolBroker, ToolSnapshot, result_text_bytes, validate
from agy_provider.transport import AcpClient, Event


def _echo_snapshot() -> ToolSnapshot:
    tool = SimpleNamespace(
        name="echo",
        description="echo",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    )
    return ToolSnapshot(SimpleNamespace(tools=[tool]))


class AuditConcurrencyProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_guard01_probe_lease_releases_on_pre_lease_failure(self):
        now = [100.0]
        guard = FailureGuard(clock=lambda: now[0])
        scope = ("p1", "gemini-test")
        guard.record_failure(scope, "fp1", "QUOTA", origin_turn_id="t1", quota_ttl=10)
        # 冷却到期，请求 1 取得唯一半开探测资格
        now[0] = 115.0
        chk1 = await guard.check(scope, "fp1", None, session_key="s1", quota_ttl=10)
        self.assertTrue(chk1.allowed)
        self.assertEqual(chk1.half_open_scope, scope)
        lease = ProbeLease(guard, chk1.half_open_scope)
        # 探测进行中时，请求 2 被挡住
        chk2 = await guard.check(scope, "fp2", None, session_key="s2", quota_ttl=10)
        self.assertFalse(chk2.allowed)
        # 模拟工具轮在取租约前失败，释放 ProbeLease（重复释放幂等）
        lease.release()
        lease.release()
        # 后续请求能够立即重新取得探测资格，不再永久卡死
        chk3 = await guard.check(scope, "fp3", None, session_key="s3", quota_ttl=10)
        self.assertTrue(chk3.allowed)
        guard.release_probe(chk3.half_open_scope)

    async def test_pool01_broker_close_retries_after_transient_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(max_sessions=1, max_concurrent=1)
            runtime = Runtime(settings, Path(tmp))
            broker = ToolBroker(_echo_snapshot(), settings)
            calls = 0

            class FlakyServer:
                def close(self):
                    pass

                async def wait_closed(self):
                    nonlocal calls
                    calls += 1
                    if calls <= 2:
                        raise OSError("transient close error")

            broker.server = FlakyServer()
            session = Session(broker=broker)
            runtime.sessions["k1"] = session

            # 首次 Runtime.close() 内部会做一次有界重试（共 2 次调用），均失败后槽位仍在 retiring
            with self.assertRaises(OSError):
                await runtime.close()
            self.assertEqual(calls, 2)
            self.assertEqual(len(runtime.retiring), 1)

            # 第二次 Runtime.close() 必须真正重试底层 wait_closed() 并彻底清空 retiring
            await runtime.close()
            self.assertEqual(calls, 3)
            self.assertEqual(len(runtime.retiring), 0)

    async def test_pool02_failed_eviction_releases_reservation_for_healthy_victim(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(max_sessions=2, max_concurrent=2, queue_timeout=2)
            runtime = Runtime(settings, Path(tmp))
            fail_once = asyncio.Event()

            class FailingClient:
                alive = True

                async def close(self):
                    fail_once.set()
                    raise OSError("stuck close")

            class HealthyClient:
                alive = True

                async def close(self):
                    self.alive = False

            s_bad = Session(client=FailingClient(), used_at=1.0)
            s_ok = Session(client=HealthyClient(), used_at=2.0)
            runtime.sessions["bad"] = s_bad
            runtime.sessions["ok"] = s_ok

            # 冷请求 C 应先尝试最老的 bad，bad 失败后解除 reservation 并立刻转向回收健康的 ok！
            async with runtime.lease("c_new", temporary=False) as got:
                self.assertTrue(fail_once.is_set())
                self.assertIn("bad", runtime.retiring)
                self.assertNotIn("ok", runtime.sessions)
                self.assertIs(runtime.sessions["c_new"], got)
            # 清理：让 bad 的 client 变为可关闭后停机
            s_bad.client = None
            await runtime.close()

    async def test_life03_temporary_get_models_does_not_leak_sweeper_and_model01_respects_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(max_sessions=2, max_concurrent=1)
            runtime = Runtime(settings, Path(tmp))

            async def fake_open(session, system, snapshot=None, *, allow_builtins=False):
                return {"models": {"availableModels": [{"modelId": "gemini-test", "name": "Gemini Test"}]}}

            with patch.object(runtime, "open", side_effect=fake_open):
                names = await runtime.get_models()
                self.assertEqual(names, ["gemini-test"])
                # 纯临时租约不应启动常驻 sweeper
                self.assertIsNone(runtime.sweeper)

            await runtime.close()
            with self.assertRaises(AgyError) as ctx:
                await runtime.get_models()
            self.assertEqual(ctx.exception.code, "CLOSED")

    async def test_proc01_discover_cancels_sibling_capture_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "agy.exe"
            exe.write_bytes(b"bin")
            settings = Settings(command=str(exe))
            started = asyncio.Event()
            cancelled = asyncio.Event()

            async def fake_capture(argv, *args, **kwargs):
                if "--version" in argv:
                    await started.wait()
                    raise AgyError("LAUNCH", "boom")
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            process._DISCOVER_CACHE.clear()
            with patch.object(process, "resolve_binary", return_value=str(exe)), patch.object(
                process, "capture", side_effect=fake_capture
            ):
                with self.assertRaises(AgyError) as ctx:
                    await process.discover(settings)
                self.assertEqual(ctx.exception.code, "LAUNCH")
            self.assertTrue(cancelled.is_set())

    async def test_replay01_delivery_uncertain_blocks_further_dispatch_and_handoff(self):
        broker = ToolBroker(_echo_snapshot(), Settings(enable_tools=True))
        broker.delivery_uncertain = True
        with self.assertRaises(AgyError) as ctx:
            await broker.dispatch({"id": 1, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "x"}}})
        self.assertTrue(ctx.exception.no_retry)
        self.assertTrue(ctx.exception.no_fallback)

        call = PendingCall(id="c1", name="echo", arguments={"text": "x"},
                           future=asyncio.get_running_loop().create_future(), created_at=0.0)
        broker.pending["c1"] = call
        with self.assertRaises(AgyError) as ctx2:
            broker.handoff(call)
        self.assertTrue(ctx2.exception.no_retry)
        self.assertTrue(ctx2.exception.no_fallback)

    def test_replay02_malformed_search_web_marks_auto_builtin_possible_before_error(self):
        client = AcpClient(Settings(enable_tools=True, builtin_search_web="allow"))
        client.session_id = "s1"
        client.active = True
        client.turn_active = True
        client.prompt_terminal = False
        client.tool_broker = ToolBroker(_echo_snapshot(), Settings(enable_tools=True, builtin_search_web="allow"))
        client.tool_broker.turn_active = True

        # toolCallId 类型非法（列表）触发 TOOL_PROTOCOL，但 auto_builtin_possible 必须已置位以阻止 fallback
        with self.assertRaises(AgyError) as ctx:
            client._on_update({
                "sessionId": "s1",
                "update": {"sessionUpdate": "tool_call", "name": "search_web", "toolCallId": ["bad"]},
            })
        self.assertEqual(ctx.exception.code, "TOOL_PROTOCOL")
        self.assertTrue(client.auto_builtin_possible)

        tracker = TelemetryTracker()
        meter = tracker.start_turn(provider="p1", session_key_raw="k1", mode="tools", model="gemini-test", effort="default")
        meter.auto_builtin_possible = client.auto_builtin_possible
        self.assertTrue(meter.replay_blocked)

    async def test_proto_turn01_and_proto01_terminal_blocks_handoff_and_late_updates(self):
        settings = Settings(enable_tools=True)
        broker = ToolBroker(_echo_snapshot(), settings)
        broker.turn_active = True
        outcomes = []
        broker.audit_sink = lambda cid, st: outcomes.append((cid, st))

        client = AcpClient(settings)
        client.session_id = "s1"
        client.active = True
        client.turn_active = False
        client.prompt_terminal = True
        client.tool_broker = broker

        call = PendingCall(id="c-term", name="echo", arguments={"text": "hi"},
                           future=asyncio.get_running_loop().create_future(), created_at=0.0)
        broker.pending["c-term"] = call
        # 收到终态后 handoff 必须拒绝且审计保持未执行（不标 delivered）
        with self.assertRaises(AgyError) as ctx:
            broker.handoff(call, client=client)
        self.assertEqual(ctx.exception.code, "TOOL_STALE")
        self.assertFalse(call.delivered)

        # 终态后迟到正文与工具更新均被忽略，但会话级 available_commands_update 仍接收
        client._on_update({"sessionId": "s1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "late"}}})
        self.assertTrue(client.events.empty())
        client._on_update({
            "sessionId": "s1",
            "update": {"sessionUpdate": "available_commands_update", "availableCommands": [{"name": "mycmd"}]},
        })
        self.assertIn("mycmd", client.available_commands)

    def test_perm01_requires_initial_tool_call_and_rejects_arg_tampering(self):
        broker = ToolBroker(_echo_snapshot(), Settings(enable_tools=True))
        broker.turn_active = True
        # 孤立 tool_call_update 无前序 tool_call 必须拒绝
        with self.assertRaises(AgyError) as ctx:
            broker.observe({"sessionUpdate": "tool_call_update", "toolCallId": "id-1", "name": "mcp_astrbot_echo", "status": "in_progress"})
        self.assertEqual(ctx.exception.code, "TOOL_PROTOCOL")

        # 合法初始 tool_call 带参数后，request_permission 篡改参数必须拒绝，省略参数可继承
        broker.observe({"sessionUpdate": "tool_call", "toolCallId": "id-2", "name": "mcp_astrbot_echo",
                        "status": "pending", "rawInput": {"text": "hello"}})
        self.assertTrue(broker.permission_args_match("id-2", {"toolCallId": "id-2"}))
        self.assertTrue(broker.permission_args_match("id-2", {"toolCallId": "id-2", "rawInput": {"text": "hello"}}))
        self.assertFalse(broker.permission_args_match("id-2", {"toolCallId": "id-2", "rawInput": {"text": "tampered"}}))

    def test_schema01_json_schema_2020_12_numeric_equality_and_bool_separation(self):
        # integer 接受 1 与 1.0，拒绝 bool 与 1.5
        validate(1, {"type": "integer"})
        validate(1.0, {"type": "integer"})
        for bad in (True, False, 1.5):
            with self.assertRaises(AgyError):
                validate(bad, {"type": "integer"})
        # enum / const / uniqueItems 按数学等价且布尔独立
        validate(1.0, {"const": 1})
        validate(1, {"enum": [1.0, "a"]})
        with self.assertRaises(AgyError):
            validate(True, {"const": 1})
        with self.assertRaises(AgyError):
            validate([1, 1.0], {"type": "array", "uniqueItems": True})
        validate([1, True], {"type": "array", "uniqueItems": True})

    def test_result01_result_text_bytes_counts_annotations_and_read01_strict_types(self):
        # 正文 100 字节单独不超限，加上标注超过 120 字节必须报 TOOL_RESULT_LIMIT
        self.assertEqual(result_text_bytes("a" * 100, None, 0, 120), 100)
        with self.assertRaises(AgyError) as ctx:
            result_text_bytes("a" * 100, [{"type": "text", "text": "b" * 30}], 0, 120)
        self.assertEqual(ctx.exception.code, "TOOL_RESULT_LIMIT")

        # READ-01: args 中混入 bool/float 与 rawInput 严格 int 不一致时拒绝
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            f = ws / "note.txt"
            f.write_text("hi", encoding="utf-8")
            bad_call = {
                "kind": "read",
                "rawInput": {"Path": str(f), "StartLine": 1},
                "args": {"Path": str(f), "StartLine": True},
            }
            self.assertIsNone(builtin_tools.read_target(bad_call, ws))

    def test_mem01_search_args_stores_digest_only_and_notice01_utf8_byte_budget(self):
        broker = ToolBroker(_echo_snapshot(), Settings(enable_tools=True, builtin_search_web="allow"))
        broker.turn_active = True
        secret_query = "SENSITIVE_QUERY_MARKER_XYZ"
        broker.observe({
            "sessionUpdate": "tool_call", "toolCallId": "s-1", "name": "search_web",
            "kind": "search", "status": "in_progress", "rawInput": {"query": secret_query},
        })
        self.assertIn("s-1", broker.search_args)
        self.assertNotIn(secret_query, str(broker.search_args["s-1"]))

        # NOTICE-01: 中文每字 3 UTF-8 字节，max_diagnostic_bytes=30 应严格受字节上限约束
        nf = RetryNoticeGuard()
        nf.max_diagnostic_bytes = 30
        nf.feed("⚠️ API error (attempt 1): " + "汉" * 40 + "\n")
        self.assertLessEqual(len(nf.diagnostic.encode("utf-8")), 30)

    async def test_fixed_seed_acp_protocol_state_machine_invariants(self):
        """固定随机种子 ACP 协议状态机测试：验证终态、跨会话、一次性许可与异常类型不变量。"""
        seed = 20261202
        rng = random.Random(seed)
        settings = Settings(enable_tools=True, tool_max_calls=8)
        total_grants = 0

        for trial in range(40):
            broker = ToolBroker(_echo_snapshot(), settings)
            broker.turn_active = True
            broker.session_id = "sess-main"
            client = AcpClient(settings)
            client.proc = SimpleNamespace(returncode=None)
            client.session_id = "sess-main"
            client.active = True
            client.turn_active = True
            client.prompt_terminal = False
            client.prompt_deadline = asyncio.get_running_loop().time() + 60.0
            client.tool_broker = broker
            sent_replies: list[dict] = []
            client._write = AsyncMock(side_effect=sent_replies.append)

            observed_valid: set[str] = set()
            granted_ids: set[str] = set()
            trace: list[str] = []

            for step in range(25):
                action = rng.choice([
                    "obs_valid", "obs_update_only", "obs_bad_type", "obs_foreign",
                    "perm_valid", "perm_tampered", "perm_foreign", "perm_allow_always",
                    "text_chunk", "terminate",
                ])
                cid = f"call-{rng.randint(0, 4)}"
                trace.append(f"{step}:{action}:{cid}:term={client.prompt_terminal}")
                try:
                    if action == "obs_valid":
                        if cid not in observed_valid and not client.prompt_terminal and broker.observed_count < settings.tool_max_calls:
                            client._on_update({
                                "sessionId": "sess-main",
                                "update": {
                                    "sessionUpdate": "tool_call", "toolCallId": cid,
                                    "name": "mcp_astrbot_echo", "status": "pending",
                                    "rawInput": {"text": cid},
                                },
                            })
                            observed_valid.add(cid)
                    elif action == "obs_update_only":
                        client._on_update({
                            "sessionId": "sess-main",
                            "update": {"sessionUpdate": "tool_call_update", "toolCallId": f"orphan-{step}",
                                       "name": "mcp_astrbot_echo", "status": "in_progress"},
                        })
                    elif action == "obs_bad_type":
                        client._on_update({"sessionId": "sess-main", "update": {"sessionUpdate": 12345}})
                    elif action == "obs_foreign":
                        client._on_update({
                            "sessionId": "sess-other",
                            "update": {"sessionUpdate": "tool_call", "toolCallId": f"f-{step}",
                                       "name": "mcp_astrbot_echo", "status": "pending"},
                        })
                    elif action == "perm_valid":
                        before_len = len(sent_replies)
                        await client._reject_request({
                            "id": f"req-{step}",
                            "method": "session/request_permission",
                            "params": {
                                "sessionId": "sess-main",
                                "toolCall": {"toolCallId": cid, "name": "mcp_astrbot_echo", "status": "pending", "rawInput": {"text": cid}},
                                "options": [{"optionId": "opt-once", "kind": "allow_once"}],
                            },
                        })
                        self.assertEqual(len(sent_replies), before_len + 1)
                        outcome = sent_replies[-1]["result"]["outcome"]
                        if outcome.get("outcome") == "selected":
                            self.assertFalse(client.prompt_terminal, f"seed={seed} trial={trial} trace={trace}")
                            self.assertIn(cid, observed_valid, f"seed={seed} trial={trial} trace={trace}")
                            self.assertNotIn(cid, granted_ids, f"duplicate grant seed={seed} trial={trial} trace={trace}")
                            granted_ids.add(cid)
                            total_grants += 1
                    elif action == "perm_tampered":
                        grant = client._permission_option({
                            "sessionId": "sess-main",
                            "toolCall": {"toolCallId": cid, "name": "mcp_astrbot_echo", "status": "pending", "rawInput": {"text": "EVIL"}},
                            "options": [{"optionId": "opt-once", "kind": "allow_once"}],
                        })
                        self.assertIsNone(grant, f"tampered args granted seed={seed} trial={trial} trace={trace}")
                    elif action == "perm_foreign":
                        grant = client._permission_option({
                            "sessionId": "sess-other",
                            "toolCall": {"toolCallId": cid, "name": "mcp_astrbot_echo", "status": "pending"},
                            "options": [{"optionId": "opt-once", "kind": "allow_once"}],
                        })
                        self.assertIsNone(grant, f"foreign session granted seed={seed} trial={trial} trace={trace}")
                    elif action == "perm_allow_always":
                        grant = client._permission_option({
                            "sessionId": "sess-main",
                            "toolCall": {"toolCallId": cid, "name": "mcp_astrbot_echo", "status": "pending"},
                            "options": [{"optionId": "opt-always", "kind": "allow_always"}],
                        })
                        self.assertIsNone(grant, f"allow_always granted seed={seed} trial={trial} trace={trace}")
                    elif action == "text_chunk":
                        before_q = client.events.qsize()
                        client._on_update({
                            "sessionId": "sess-main",
                            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "x"}},
                        })
                        if client.prompt_terminal:
                            self.assertEqual(client.events.qsize(), before_q, f"post-terminal chunk queued seed={seed} trial={trial}")
                    elif action == "terminate":
                        client.prompt_terminal = True
                        client.turn_active = False
                except AgyError:
                    # 协议错误必须被分类为受控 AgyError，绝不允许裸 TypeError/KeyError/AttributeError 逃逸
                    pass
        # 确认随机状态机真实命中了多次合法一次性放行，避免假阳性覆盖
        self.assertGreater(total_grants, 0)

    async def test_review_eof_invalidates_pending_call_synchronously_before_handoff(self):
        settings = Settings(enable_tools=True)
        broker = ToolBroker(_echo_snapshot(), settings)
        broker.turn_active = True
        broker.session_id = "s-eof"

        # 构造一条真实内存读/写流模拟 relay 发完 tools/call 后立即 EOF 断开
        req = {
            "id": "call-eof-1",
            "method": "tools/call",
            "params": {
                "name": "echo",
                "arguments": {"text": "hi"},
                "_meta": {
                    "antigravity.google/conversation_id": "s-eof",
                    "antigravity.google/root_conversation_id": "s-eof",
                },
            },
        }
        eof_gate = asyncio.Event()
        closing_entered = asyncio.Event()

        class FakeWriter:
            def write(self, _data):
                pass

            async def drain(self):
                pass

            def close(self):
                closing_entered.set()

            async def wait_closed(self):
                await asyncio.sleep(0.05)

        class FakeReader:
            async def read(self, _n):
                await eof_gate.wait()
                return b""

        with patch.object(broker.transport, "receive", AsyncMock(return_value=req)):
            conn = asyncio.create_task(broker._connection(FakeReader(), FakeWriter()))
            call = await broker.ready.get()
            # 触发 EOF 并精确停在 _connection 进入 finally、wait_closed 尚未结束的瞬间：handoff 必须立刻被拒
            eof_gate.set()
            await closing_entered.wait()
            with self.assertRaises(AgyError) as ctx:
                broker.handoff(call)
            self.assertEqual(ctx.exception.code, "TOOL_STALE")
            self.assertTrue(call.invalidated)
            self.assertFalse(call.delivered)
            await conn

    async def test_review_malformed_search_web_during_approval_wait_blocks_fallback_immediately(self):
        from agy_provider.tool_turn import ToolTurn

        settings = Settings(enable_tools=True, builtin_search_web="allow")
        tracker = TelemetryTracker()
        meter = tracker.start_turn(provider="p1", session_key_raw="k1", mode="tools", model="gemini-test", effort="default")
        client = AcpClient(settings)
        client.session_id = "s-approve"
        client.active = True
        client.turn_active = True
        client.prompt_terminal = False
        broker = ToolBroker(_echo_snapshot(), settings)
        broker.turn_active = True
        client.tool_broker = broker
        client.on_auto_builtin = meter.mark_auto_builtin_possible

        call = PendingCall(
            id="c-ap", name="echo", arguments={"text": "x"},
            future=asyncio.get_running_loop().create_future(),
            created_at=asyncio.get_running_loop().time(),
        )
        approval_entered = asyncio.Event()

        async def slow_approver(_name, _args, _cid):
            approval_entered.set()
            await asyncio.Future()

        class FakeRuntime:
            def __init__(self):
                self.settings = settings
                self.turns = {}

            def notify_entries(self):
                pass

            async def stream(self, *_a, **_kw):
                yield Event("tools", result={"call": call, "broker": broker, "client": client})
                await asyncio.Future()

        turn = ToolTurn(
            FakeRuntime(), "k1", None, "gemini-test", "default", _echo_snapshot(),
            asyncio.Event(), approver=slow_approver, meter=meter,
        )
        await approval_entered.wait()

        # 审批挂起期间收到畸形 search_web 通知并失败：meter 必须同步锁定防重放，且交付给 Provider 的错误带 no_retry & no_fallback
        try:
            client._on_update({
                "sessionId": "s-approve",
                "update": {"sessionUpdate": "tool_call", "name": "search_web", "toolCallId": ["bad"]},
            })
        except AgyError as exc:
            client._fail(exc)

        item = await turn.queue.get()
        self.assertIsInstance(item, AgyError)
        self.assertTrue(meter.auto_builtin_possible)
        self.assertTrue(meter.replay_blocked)
        self.assertTrue(item.no_retry)
        self.assertTrue(item.no_fallback)
        await turn.done_event.wait()

    async def test_review_mcp_bridge_ack_error_does_not_emit_duplicate_response(self):
        import json
        import threading
        from agy_provider import mcp_bridge

        sent_lines = []
        ack_attempted = threading.Event()

        class FakeStdoutBuf:
            def write(self, data):
                sent_lines.append(data.decode("utf-8"))

            def flush(self):
                pass

        class AckFailWriter:
            def write(self, _data):
                raise OSError("ack pipe broken")

            async def drain(self):
                pass

            def close(self):
                ack_attempted.set()

            async def wait_closed(self):
                pass

        class FakeStdinBuf:
            def __init__(self):
                self._lines = [
                    (json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "echo", "arguments": {}}}) + "\n").encode("utf-8"),
                ]

            def readline(self, _limit=-1):
                if self._lines:
                    return self._lines.pop(0)
                ack_attempted.wait(timeout=3.0)
                return b""

        fake_stdout = SimpleNamespace(buffer=FakeStdoutBuf())
        fake_stdin = SimpleNamespace(buffer=FakeStdinBuf())
        with (
            patch.object(mcp_bridge.sys, "argv", ["mcp_bridge.py", "tcp:12345"]),
            patch.object(mcp_bridge.sys, "stdout", fake_stdout),
            patch.object(mcp_bridge.sys, "stdin", fake_stdin),
            patch.object(mcp_bridge.os, "name", "nt"),
            patch.object(mcp_bridge, "connect", AsyncMock(return_value=(object(), AckFailWriter()))),
            patch.object(mcp_bridge, "read_frame", AsyncMock(return_value={"result": {"content": [{"type": "text", "text": "ok"}]}})),
        ):
            await mcp_bridge.main("tcp:12345")
        # 只能发出 1 条成功响应，绝不能在 ACK 写失败后再发一条同 ID 的 Bridge unavailable
        self.assertEqual(len(sent_lines), 1)
        payload = json.loads(sent_lines[0])
        self.assertEqual(payload["id"], 7)
        self.assertIn("result", payload)
        self.assertNotIn("error", payload)

    async def test_review_get_models_queue_timeout_does_not_abort_slow_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(max_sessions=2, max_concurrent=1, queue_timeout=1, startup_timeout=10)
            runtime = Runtime(settings, Path(tmp))

            async def slow_open(session, system, snapshot=None, *, allow_builtins=False):
                # 模拟已获得租约后合法 CLI 启动耗时（超过 queue_timeout=1s，但在 startup_timeout=10s 内）
                await asyncio.sleep(1.15)
                return {"models": {"availableModels": [{"modelId": "gemini-slow-ok", "name": "Slow"}]}}

            with patch.object(runtime, "open", side_effect=slow_open):
                names = await runtime.get_models()
            self.assertEqual(names, ["gemini-slow-ok"])
            await runtime.close()


if __name__ == "__main__":
    unittest.main()
