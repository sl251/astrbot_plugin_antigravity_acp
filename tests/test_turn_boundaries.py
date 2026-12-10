"""核心轮次分层边界与提前关闭、取消、终态交付的清理契约。"""

import ast
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests import astrbot_stub  # noqa: F401 —— 安装离线宿主日志替身。
from agy_provider import sessions
from agy_provider.config import Settings
from agy_provider.messages import digest, normalize
from agy_provider.transport import Event


ROOT = Path(__file__).resolve().parents[1]


class TurnBoundaryTests(unittest.TestCase):
    def test_runtime_runner_has_no_host_adapter_dependencies(self):
        tree = ast.parse((ROOT / "agy_provider/turn_runner.py").read_text(encoding="utf-8"))
        forbidden = {
            "provider", "host_turn", "host_registry", "host_compat",
            "onboarding", "monitoring", "main", "logging",
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(forbidden.intersection(alias.name.split(".")))
                    self.assertNotEqual(alias.name.split(".")[0], "astrbot")
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").split(".")
                self.assertFalse(forbidden.intersection(module))
                if node.level and node.module is None:
                    self.assertFalse(forbidden.intersection(a.name for a in node.names))
                if module[0] == "astrbot":
                    self.assertEqual(node.module, "astrbot.api")
                    self.assertEqual([a.name for a in node.names], ["logger"])

    def test_host_normalization_does_not_own_host_response_objects(self):
        tree = ast.parse((ROOT / "agy_provider/host_turn.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                self.assertNotEqual(node.id, "LLMResponse")
            elif isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "LLMResponse")
            elif isinstance(node, ast.Import):
                self.assertNotIn("logging", [a.name for a in node.names])
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "logging")
                self.assertNotIn("LLMResponse", [a.name for a in node.names])


class TurnExitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agy-turn-boundaries-")
        self.addCleanup(temp.cleanup)
        self.runtime = sessions.Runtime(Settings(auth_bridge=False), Path(temp.name))
        self.addAsyncCleanup(self.runtime.close)
        self.actions = []

        async def close_client():
            self.assertIsNone(self.client.on_auto_builtin)
            self.actions.append("client_closed")

        async def close_broker():
            self.actions.append("broker_closed")

        def end_turn():
            self.assertEqual(self.runtime.active_leases, 1)
            self.assertIsNone(self.client.on_auto_builtin)
            self.actions.append("broker_ended")

        self.client = SimpleNamespace(
            alive=True, capabilities={}, prompt_sent=False, close=close_client,
        )
        self.broker = SimpleNamespace(
            begin_turn=Mock(), end_turn=end_turn, close=close_broker,
        )

        async def open_session(session, system, snapshot=None):
            session.client, session.broker = self.client, self.broker
            return {}

        release = self.runtime._release

        async def observe_release(*args):
            self.actions.append("lease_released")
            await release(*args)

        self.enterContext(patch.object(self.runtime, "open", side_effect=open_session))
        self.enterContext(patch.object(self.runtime, "_release", side_effect=observe_release))
        self.select = self.enterContext(patch.object(sessions, "select", AsyncMock()))

    def stream(self):
        request = normalize([], "synthetic", None, None, 1024)
        return request, self.runtime.stream(request, "session", "model", "default")

    def source_closed(self):
        self.assertEqual(self.runtime.active_leases, 1)
        self.actions.append("source_closed")

    def assert_interrupted_cleanup(self):
        self.assertEqual(self.actions, [
            "source_closed", "broker_ended", "lease_released",
            "broker_closed", "client_closed",
        ])
        self.assertEqual(self.runtime.active_leases, 0)
        self.assertNotIn("session", self.runtime.sessions)
        self.assertEqual(self.runtime.telemetry.history[-1]["status"], "cancelled")
        self.assertEqual(len(self.runtime.telemetry.history), 1)

    async def test_aclose_waits_for_source_and_broker_before_releasing_lease(self):
        async def events(client, prompt, broker):
            try:
                client.prompt_sent = True
                yield Event("text", "partial")
                self.fail("提前关闭后继续推进了原生提示词")
            finally:
                self.source_closed()

        _, source = self.stream()
        with patch.object(sessions, "tool_events", events):
            self.assertEqual((await anext(source)).text, "partial")
            await source.aclose()
        self.select.assert_awaited_once()
        self.assert_interrupted_cleanup()

    async def test_cancellation_joins_source_before_releasing_lease(self):
        waiting = asyncio.Event()

        async def events(client, prompt, broker):
            try:
                client.prompt_sent = True
                yield Event("text", "partial")
                waiting.set()
                await asyncio.Event().wait()
            finally:
                self.source_closed()

        _, source = self.stream()
        with patch.object(sessions, "tool_events", events):
            await anext(source)
            pending = asyncio.create_task(anext(source))
            try:
                await asyncio.wait_for(waiting.wait(), 1)
            finally:
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                await source.aclose()
        self.assert_interrupted_cleanup()

    async def test_aclose_after_done_preserves_committed_history_and_success(self):
        async def events(client, prompt, broker):
            try:
                client.prompt_sent = True
                yield Event("text", "answer")
                yield Event("done", result={"stopReason": "end_turn"})
                self.fail("终态交付后继续推进了原生提示词")
            finally:
                self.source_closed()

        request, source = self.stream()
        with patch.object(sessions, "tool_events", events):
            await anext(source)
            self.assertEqual((await anext(source)).kind, "done")
            await source.aclose()
        self.assertEqual(self.actions, ["source_closed", "broker_ended", "lease_released"])
        self.assertEqual(self.runtime.active_leases, 0)
        self.assertEqual(self.runtime.sessions["session"].host_expected, request.hashes + [
            digest({"role": "assistant", "content": "answer"}),
        ])
        self.assertEqual(self.runtime.telemetry.history[-1]["status"], "ok")
        self.assertEqual(len(self.runtime.telemetry.history), 1)

    async def test_athrow_preserves_error_settlement_and_releases_lease(self):
        from agy_provider.errors import AgyError

        async def events(client, prompt, broker):
            try:
                client.prompt_sent = True
                yield Event("text", "partial")
                self.fail("athrow 注入后不应继续推进原生提示词")
            finally:
                self.source_closed()

        request = normalize([], "synthetic", None, None, 1024)
        source = self.runtime.stream(
            request, "session", "model", "default", provider_id="example",
        )
        with patch.object(sessions, "tool_events", events):
            self.assertEqual((await anext(source)).text, "partial")
            with self.assertRaises(AgyError):
                await source.athrow(AgyError("QUOTA", "synthetic"))
        self.assertEqual(self.actions, [
            "source_closed", "broker_ended", "lease_released",
            "broker_closed", "client_closed",
        ])
        self.assertEqual(self.runtime.active_leases, 0)
        self.assertEqual(self.runtime.telemetry.history[-1]["status"], "error")
        self.assertEqual(self.runtime.telemetry.history[-1]["error_code"], "QUOTA")
