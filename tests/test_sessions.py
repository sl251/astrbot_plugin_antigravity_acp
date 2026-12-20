import asyncio
import base64
import binascii
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
import zlib
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401 -- install the offline host logger

from tests.fixture_env import fake_cli_controls

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.media import prepare_media
from agy_provider.messages import (
    TRANSIENT_SYSTEM_NOTICE,
    ConversationInput,
    digest,
    normalize,
    prepare_context,
)
from agy_provider.paths import remove_tree_robust
from agy_provider.process import LaunchInfo, launch_args as real_launch_args, populate_home
from agy_provider.session_admin import session_snapshot
from agy_provider.sessions import (
    Runtime,
    SentWindow,
    Session,
    compare_history,
    decide_reuse,
)
from agy_provider.tool_turn import ToolTurn
from agy_provider.tools import PendingCall, ToolSnapshot
from agy_provider.transport import AcpClient

FIXTURE = Path(__file__).with_name("fake_cli.py")


def _tool(name, description="desc", properties=None):
    return SimpleNamespace(
        active=True,
        name=name,
        description=description,
        parameters={
            "type": "object",
            "properties": properties or {},
            "additionalProperties": False,
        },
    )


def _read_cli_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class SessionReuseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(fake_cli_controls())
        self.temp = tempfile.TemporaryDirectory(prefix="agy-sessions-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log_path = self.root / "cli.jsonl"

    async def _run_turn(self, runtime, request, key="sess-1", model="gemini-test", effort="low"):
        text_parts = []
        done_event = None
        async for event in runtime.stream(request, key, model, effort):
            if event.kind == "text":
                text_parts.append(event.text)
            elif event.kind == "done":
                done_event = event
        return "".join(text_parts), done_event

    async def test_legacy_variant_configuration_reuses_session_with_resolved_effort(self):
        settings = Settings(auth_bridge=False, thought_level="low")
        runtime = Runtime(settings, self.root / "rt")
        self.addAsyncCleanup(runtime.close)
        model = "gemini-4-hydrogen-high"
        req1 = normalize([], "first", "system", [], settings.history_bytes)
        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.25", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "variant-catalog"]),
        ):
            answer, _ = await self._run_turn(runtime, req1, model=model, effort="default")
            req2 = normalize([*req1.messages, {"role": "assistant", "content": answer}],
                             "second", "system", [], settings.history_bytes)
            answer2, _ = await self._run_turn(runtime, req2, model=model, effort="default")

        self.assertEqual((answer, answer2), ("reply:1", "reply:2"))
        session = runtime.sessions["sess-1"]
        self.assertEqual((session.model, session.effort), (model, "default"))
        self.assertEqual(session.client.confirmed_model, "gemini-4-hydrogen")
        self.assertTrue(runtime.telemetry.history[-1]["reused"])
        self.assertEqual(runtime.telemetry.history[-1]["effort"], "high")
        row, = session_snapshot(runtime, "acp-test", "test-scope")
        self.assertEqual((row["selected_model"], row["negotiated_model"]), (model, "gemini-4-hydrogen"))
        session.client.context_usage.model_known = False
        self.assertIsNone(session_snapshot(runtime, "acp-test", "test-scope")[0]["negotiated_model"])
        calls = _read_cli_log(self.log_path)
        self.assertEqual([(r["option"], r["value"]) for r in calls if r["event"] == "config"], [
            ("model", "gemini-4-hydrogen"), ("thought_level", "high"),
        ])

    async def test_cancel_during_home_creation_and_cleanup_with_concurrent_shutdown(self):
        runtime = Runtime(Settings(auth_bridge=False), self.root)
        self.enterContext(patch.object(runtime, "launch_info", AsyncMock(return_value=LaunchInfo("fake", "1.5.2", False))))
        loop = asyncio.get_running_loop()
        created, removing = asyncio.Event(), asyncio.Event()
        finish_write, finish_remove = threading.Event(), threading.Event()
        other = runtime.root / "session-other"
        other.mkdir(parents=True)
        sentinel = other / "keep"
        sentinel.touch()

        def populate(home, *args, **kwargs):
            populate_home(home, *args, **kwargs)
            loop.call_soon_threadsafe(created.set)
            if not finish_write.wait(5):
                raise AssertionError("creation barrier timed out")

        def remove(home, *, strict):
            self.assertNotEqual(home, other)
            loop.call_soon_threadsafe(removing.set)
            if not finish_remove.wait(5):
                raise AssertionError("cleanup barrier timed out")
            remove_tree_robust(home, strict=strict)

        async def open_session():
            async with runtime.lease("cold", False) as session:
                await runtime.open(session, "synthetic persona")

        with (patch("agy_provider.sessions.populate_home", populate),
              patch("agy_provider.sessions.remove_tree_robust", remove),
              patch("agy_provider.sessions.AcpClient") as client):
            request = asyncio.create_task(open_session())
            try:
                await asyncio.wait_for(created.wait(), 2)
                home = runtime.sessions["cold"].home
                self.assertTrue((home / "workspace" / "AGENTS.md").is_file())
                request.cancel()
                close = asyncio.create_task(runtime.close())
                await asyncio.sleep(0)
                request.cancel()
                finish_write.set()
                await asyncio.wait_for(removing.wait(), 2)
                request.cancel()
                close.cancel()
                await asyncio.sleep(0)
                self.assertFalse(close.done())
                self.assertFalse(request.done())
            finally:
                finish_write.set()
                finish_remove.set()
            for task in (request, close):
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
            await runtime.close()
            client.assert_not_called()
        self.assertFalse(home.exists())
        self.assertTrue(sentinel.exists())
        self.assertEqual(runtime.pool_stats()["active_sessions"], 0)

    async def test_partial_home_write_failure_rolls_back_before_lease_returns(self):
        runtime = Runtime(Settings(auth_bridge=False), self.root)
        self.addAsyncCleanup(runtime.close)
        self.enterContext(patch.object(runtime, "launch_info", AsyncMock(return_value=LaunchInfo("fake", "1.5.2", False))))

        def fail(home, *args, **kwargs):
            (home / "partial").write_text("synthetic")
            raise OSError("write failed")

        with patch("agy_provider.sessions.populate_home", fail):
            with self.assertRaisesRegex(OSError, "write failed"):
                async with runtime.lease("cold", False) as session:
                    await runtime.open(session, "synthetic persona")
        self.assertEqual(list(runtime.root.iterdir()), [])
        self.assertEqual(runtime.callers, 0)

    async def test_runtime_discovery_refreshes_version_and_flags_after_atomic_replacement(self):
        binary = self.root / "agy.exe"
        incoming = self.root / "new-agy.exe"
        binary.write_bytes(b"v1")
        incoming.write_bytes(b"v2")
        if os.name == "posix":
            binary.chmod(0o755)
            incoming.chmod(0o755)
        stamp = binary.stat()
        os.utime(incoming, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        runtime = Runtime(Settings(command=str(binary)), self.root)
        self.addAsyncCleanup(runtime.close)
        capture = AsyncMock(side_effect=[
            "agy 1.5.20", "--gemini-dir --app-data-dir --login",
            "agy 1.5.21", "--gemini-dir --app-data-dir --disable-telemetry",
        ])
        with patch("agy_provider.process.capture", capture):
            first = await runtime.launch_info()
            self.assertIs(await runtime.launch_info(), first)
            self.assertEqual(capture.await_count, 2)
            incoming.replace(binary)
            second = await runtime.launch_info()
            self.assertEqual(capture.await_count, 4)
        self.assertEqual((first.version, second.version), ("agy 1.5.20", "agy 1.5.21"))
        self.assertTrue(first.supports_login)
        self.assertFalse(second.supports_login)
        self.assertTrue(second.disable_telemetry)

    async def test_model_catalog_follows_new_cli_without_retiring_running_sessions(self):
        runtime = Runtime(Settings(auth_bridge=False, max_sessions=2), self.root)
        self.addAsyncCleanup(runtime.close)
        old, new = ("old",), ("new",)
        running = SimpleNamespace(alive=True, close=AsyncMock())

        async def open_catalog(session, system):
            session.cli_identity = current.return_value
            version = session.cli_identity[0]
            return {"models": {"availableModels": [{"modelId": f"gemini-{version}"}]}}

        with (
            patch("agy_provider.sessions.configured_binary_identity", return_value=old) as current,
            patch.object(runtime, "open", side_effect=open_catalog) as opened,
        ):
            async with runtime.lease("active", temporary=False) as active:
                active.client = running
                active.cli_identity = old
                self.assertEqual(await runtime.get_models(), ["gemini-old"])
                self.assertEqual(await runtime.get_models(), ["gemini-old"])
                current.return_value = new
                self.assertEqual(await runtime.get_models(), ["gemini-new"])
                self.assertEqual(opened.await_count, 2)
                self.assertIs(active.client, running)
                running.close.assert_not_awaited()

    async def test_eviction_keeps_slot_without_blocking_an_unrelated_lease(self):
        settings = Settings.from_dict(
            {"max_sessions": 2, "max_concurrent": 2, "idle_ttl": 86400}
        )
        runtime = Runtime(settings, self.root, clock=lambda: 60)
        started, finish = asyncio.Event(), asyncio.Event()
        self.addAsyncCleanup(runtime.close)
        self.addCleanup(finish.set)

        async def slow_close():
            started.set()
            await finish.wait()

        victim = Session(client=SimpleNamespace(alive=True, close=AsyncMock(side_effect=slow_close)), used_at=0)
        survivor = Session(client=SimpleNamespace(alive=True, close=AsyncMock()), used_at=30)
        runtime.sessions.update(old=victim, live=survivor)

        async def acquire(key, deadline=None):
            async with runtime.lease(key, False, deadline=deadline) as session:
                return session

        waiter = asyncio.create_task(acquire("new"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.assertIs(await asyncio.wait_for(acquire("live"), 1), survivor)
            self.assertEqual(runtime.pool_stats()["live_processes"], 2)
            async with runtime.lease("live", False):
                for key in ("old", "another", "new"):
                    with self.assertRaises(AgyError) as failure:
                        await acquire(key, asyncio.get_running_loop().time() + 0.05)
                    self.assertEqual(failure.exception.code, "BUSY")
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertEqual(runtime.pool_stats()["active_sessions"], 2)
        finally:
            finish.set()
        await acquire("replacement")
        self.assertEqual(runtime.callers, 0)
        self.assertFalse(runtime.retiring)
        self.assertFalse(runtime.reservations)

    async def test_sweeper_reaps_idle_session_only_at_extended_ttl(self):
        settings = Settings.from_dict({"idle_ttl": 86400})
        now = 0
        runtime = Runtime(settings, self.root, clock=lambda: now)
        self.addAsyncCleanup(runtime.close)
        home = self.root / "idle-home"
        home.mkdir()
        close_idle = AsyncMock()
        runtime.sessions["idle"] = Session(
            home=home, used_at=0, client=SimpleNamespace(alive=True, close=close_idle),
        )
        runtime.sessions["busy"] = Session(used_at=0, busy=True)
        runtime.sessions["recent"] = Session(used_at=1)

        async def advance(delay):
            nonlocal now
            self.assertEqual(delay, 30)
            if now == 0:
                now = 86399
            elif now == 86399:
                self.assertIn("idle", runtime.sessions)
                now = 86400
            else:
                raise asyncio.CancelledError

        with patch("agy_provider.sessions.asyncio.sleep", side_effect=advance):
            with self.assertRaises(asyncio.CancelledError):
                await runtime._sweep()
        self.assertEqual(set(runtime.sessions), {"busy", "recent"})
        await runtime.retiring["idle"][1]
        close_idle.assert_awaited_once()
        self.assertFalse(home.exists())
        self.assertFalse(runtime.retiring)

    async def test_pool_lock_and_capacity_waits_honor_deadline(self):
        runtime = Runtime(Settings(max_concurrent=1, max_sessions=1), self.root)
        self.addAsyncCleanup(runtime.close)
        loop = asyncio.get_running_loop()

        async def queued():
            with self.assertRaises(AgyError) as failure:
                async with runtime.lease("other", False, deadline=loop.time() + 0.04):
                    self.fail("unexpected admission")
            self.assertEqual(failure.exception.code, "BUSY")

        async with runtime.pool:
            await asyncio.wait_for(queued(), 1)
        async with runtime.lease("active", False, deadline=loop.time() + 0.02):
            await asyncio.wait_for(queued(), 1)
        self.assertEqual(runtime.callers, 0)

    async def test_shutdown_after_history_trim_stops_before_prompt(self):
        runtime = Runtime(Settings(auth_bridge=False, history_bytes=4096), self.root)
        self.addAsyncCleanup(runtime.close)
        request = ConversationInput(system="", messages=[
            {"role": "user", "content": "old" * 2000},
            {"role": "assistant", "content": "old response"},
            {"role": "user", "content": "current"},
        ])
        client = SimpleNamespace(alive=True, close=AsyncMock(), wait_for_available_commands=AsyncMock())

        async def open_session(session, *args):
            session.client = client
            return {}

        with patch.object(runtime, "open", side_effect=open_session), \
                patch("agy_provider.sessions.select", new_callable=AsyncMock), \
                patch("agy_provider.sessions.tool_events") as generate:
            async with aclosing(runtime.stream(request, "session", "gemini-test", "low")) as stream:
                trimmed = await anext(stream)
                self.assertEqual(trimmed.kind, "history_trimmed")
                self.assertGreater(trimmed.result["omitted_messages"], 0)
                await asyncio.wait_for(runtime.close(), 3)
                with self.assertRaises(AgyError) as caught:
                    await anext(stream)
                self.assertEqual(caught.exception.code, "CLOSED")
        generate.assert_not_called()
        client.close.assert_awaited_once()
        self.assertEqual(runtime.active_leases, 0)

    async def test_close_before_tool_task_starts_wakes_waiting_consumer(self):
        runtime = Runtime(Settings(), self.root)
        self.addAsyncCleanup(runtime.close)
        turn = ToolTurn(runtime, None, "key", "model", "low", ToolSnapshot(None), asyncio.Event())
        runtime.turns["key"] = turn
        await turn.close()
        self.assertTrue(turn.done_event.is_set())
        self.assertNotIn("key", runtime.turns)
        with self.assertRaises(AgyError) as failure:
            await asyncio.wait_for(anext(turn.events()), 1)
        self.assertEqual(failure.exception.code, "CANCELLED")

    async def test_shutdown_joins_sweeper_retirement_once(self):
        runtime = Runtime(Settings(idle_ttl=0.01), self.root)
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow_close():
            started.set()
            await finish.wait()

        close_client = AsyncMock(side_effect=slow_close)
        runtime.sessions["idle"] = Session(client=SimpleNamespace(alive=True, close=close_client), used_at=0)
        async with runtime.lease("active", False):
            await asyncio.wait_for(started.wait(), 2)
            shutdown = asyncio.create_task(runtime.close())
            try:
                await asyncio.sleep(0)
                self.assertFalse(shutdown.done())
            finally:
                finish.set()
            await asyncio.wait_for(shutdown, 2)
        close_client.assert_awaited_once()
        self.assertEqual(runtime.pool_stats()["active_sessions"], 0)

    def use_echo_cli(self):
        self.enterContext(patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}))
        self.enterContext(patch(
            "agy_provider.sessions.discover", return_value=LaunchInfo("fake", "1.6.1", False),
        ))
        self.enterContext(patch(
            "agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"],
        ))

    async def test_default_disabled_resume_does_not_reopen_or_modify_old_profiles(self):
        self.use_echo_cli()
        root = self.root / "instance"
        legacy = root / "resume"
        slot = legacy / ("slot-" + "a" * 32)
        slot.mkdir(parents=True)
        index = legacy / "index-v1.json"
        index.write_bytes(b"stale")
        settings = Settings.from_dict({"auth_bridge": False})
        self.assertFalse(settings.experimental_session_resume)
        first = Runtime(settings, root)
        second = Runtime(settings, root)
        self.addAsyncCleanup(first.close)
        self.addAsyncCleanup(second.close)
        await first.initialize_resume()
        self.assertFalse(legacy.exists())
        await self._run_turn(first, normalize([], "first", None, [], 1024))
        old = first.sessions["sess-1"].home
        history = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "reply:1"}]
        await self._run_turn(second, normalize(history, "next", None, [], 1024))
        new = second.sessions["sess-1"].home
        self.assertNotEqual(new, old)
        self.assertTrue(new.is_relative_to(second.root))
        await first.close()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        await second.close()
        self.assertFalse(new.exists())
        self.assertFalse(legacy.exists())
        events = _read_cli_log(self.log_path)
        self.assertEqual(sum(e["event"] == "new" for e in events), 2)
        self.assertEqual(sum(e["event"] == "resume" for e in events), 0)
        prompts = [e for e in events if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertIn("first", "".join(prompts[1]["texts"]))

    async def test_login_and_shutdown_block_queued_prompt_at_write_lock(self):
        self.use_echo_cli()
        write = AcpClient._write
        for reason in ("login", "shutdown", "stale", "stale_exited"):
            runtime = Runtime(Settings(auth_bridge=False), self.root)
            self.addAsyncCleanup(runtime.close)
            waiting = asyncio.Event()

            async def blocked(client, obj, **kwargs):
                if obj.get("method") == "session/prompt":
                    await client.write_lock.acquire()
                    waiting.set()
                await write(client, obj, **kwargs)

            with patch.object(AcpClient, "_write", blocked):
                task = asyncio.create_task(self._run_turn(runtime, normalize([], "one", None, [], 1024)))
                await asyncio.wait_for(waiting.wait(), 5)
                client = runtime.sessions["sess-1"].client
                real_proc = client.proc
                try:
                    if reason == "shutdown":
                        runtime.stopped = True
                    elif reason == "stale":
                        client.reusable = False
                        client.stderr_diagnostics.append(("NETWORK", "session/prompt"))
                    elif reason == "stale_exited":
                        # 即使子进程同时退出并留下 NETWORK stderr，本地撤销仍须保持 CLOSED + no_retry。
                        client.reusable = False
                        client.stderr_diagnostics.append(("NETWORK", "session/prompt"))
                        client.proc = SimpleNamespace(returncode=1, stdin=real_proc.stdin)
                    else:
                        runtime.invalidate_auth()
                finally:
                    client.write_lock.release()
                try:
                    with self.assertRaises(AgyError) as caught:
                        await task
                finally:
                    client.proc = real_proc
                self.assertEqual(caught.exception.code, "AUTH" if reason == "login" else "CLOSED")
                if reason != "shutdown":
                    self.assertTrue(caught.exception.no_retry)
                self.assertFalse(client.prompt_sent)
                self.assertIsNone(client.pre_prompt_guard)
                self.assertFalse(runtime.sessions)
            await runtime.close()
        self.assertFalse(any(e["event"] == "prompt" for e in _read_cli_log(self.log_path)))

    async def test_auth_changed_eviction_propagates_to_telemetry_and_cost_report(self):
        from agy_provider.telemetry import format_cost_report

        self.use_echo_cli()
        runtime = Runtime(Settings(auth_bridge=False), self.root)
        self.addAsyncCleanup(runtime.close)
        await self._run_turn(runtime, normalize([], "first", None, [], 1024))
        self.assertIn("sess-1", runtime.sessions)
        runtime.invalidate_auth()
        self.assertNotIn("sess-1", runtime.sessions)
        await runtime.retiring["sess-1"][1]

        history = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "reply:1"}]
        await self._run_turn(runtime, normalize(history, "second", None, [], 1024))
        session = runtime.sessions["sess-1"]
        self.assertEqual(session.last_turn["reused"], False)
        self.assertEqual(session.last_turn["primary_reason"], "auth_changed")
        self.assertEqual(session.last_turn["rebuild_reasons"], ["auth_changed"])

        summary = runtime.telemetry.monitor_summary()
        self.assertEqual(summary["rebuild_summary"]["reason"], "auth_changed")
        self.assertIn(["auth_changed", 1], summary["rebuild_reasons"])
        recent = runtime.telemetry.safe_recent_turns()
        self.assertEqual(recent[0]["rebuild_reasons"], ["auth_changed"])

        report = format_cost_report(
            [{
                "provider_id": "p-auth",
                "model": "gemini-test",
                "tools_mode": "chat",
                "effective_mode": "chat",
                "summary": runtime.telemetry.summarize(),
                "pool": runtime.pool_stats(),
            }],
            {"session_reuse_mode": "strict", "history_bytes": 160000, "enable_tools": False},
        )
        self.assertIn("登录状态变更", report)
        self.assertNotIn("auth_changed", report)

    async def test_invalidate_auth_during_open_fails_fast_before_home_and_after_new_session(self):
        self.use_echo_cli()

        # 场景 1：launch_info 期间触发登录失效，应立即中止，不得再创建隔离目录。
        runtime = Runtime(Settings(auth_bridge=False), self.root / "rt-launch")
        self.addAsyncCleanup(runtime.close)

        async def discover_then_invalidate(_settings):
            runtime.invalidate_auth()
            return LaunchInfo("fake", "1.6.1", False)

        with (
            patch("agy_provider.sessions.discover", side_effect=discover_then_invalidate),
            patch("agy_provider.sessions.allocate_home") as alloc,
            self.assertRaises(AgyError) as caught,
        ):
            await self._run_turn(runtime, normalize([], "one", None, [], 1024))
        self.assertEqual(caught.exception.code, "AUTH")
        self.assertTrue(caught.exception.no_retry)
        alloc.assert_not_called()
        self.assertFalse(runtime.sessions)
        await runtime.close()

        # 场景 2：new_session 返回瞬间触发登录失效，应在 open() 内立即中止，不再进入 select 或发包。
        runtime2 = Runtime(Settings(auth_bridge=False), self.root / "rt-new-session")
        self.addAsyncCleanup(runtime2.close)
        real_new_session = AcpClient.new_session

        async def new_session_then_invalidate(client, cwd, mcp_servers=None):
            result = await real_new_session(client, cwd, mcp_servers)
            runtime2.invalidate_auth()
            return result

        with (
            patch.object(AcpClient, "new_session", new_session_then_invalidate),
            patch("agy_provider.sessions.select", AsyncMock()) as mock_select,
            self.assertRaises(AgyError) as caught2,
        ):
            await self._run_turn(runtime2, normalize([], "two", None, [], 1024))
        self.assertEqual(caught2.exception.code, "AUTH")
        self.assertTrue(caught2.exception.no_retry)
        mock_select.assert_not_called()
        self.assertFalse(runtime2.sessions)
        await runtime2.close()
        self.assertFalse(any(e["event"] == "prompt" for e in _read_cli_log(self.log_path)))

    async def test_handshake_close_failure_does_not_replace_original_error(self):
        self.use_echo_cli()
        runtime = Runtime(Settings(auth_bridge=False), self.root)
        self.addAsyncCleanup(runtime.close)
        error = AgyError("POLICY", "blocked", no_retry=True, no_fallback=True)
        close = AcpClient.close
        attempts = 0

        async def fail_once(client):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise PermissionError()
            await close(client)

        with (patch.object(AcpClient, "request", side_effect=error),
              patch.object(AcpClient, "close", fail_once),
              self.assertRaises(AgyError) as caught):
            await self._run_turn(runtime, normalize([], "one", None, [], 1024))
        self.assertIs(caught.exception, error)
        self.assertTrue(error.no_retry and error.no_fallback)
        self.assertEqual(attempts, 2)
        self.assertFalse(runtime.sessions or runtime.retiring)

    async def test_cleanup_failures_preserve_error_and_retry_retirement(self):
        self.use_echo_cli()
        runtime = Runtime(Settings(auth_bridge=False), self.root)
        self.addAsyncCleanup(runtime.close)
        error = AgyError("REGION", "blocked", no_retry=True, no_fallback=True)
        with (patch.object(AcpClient, "new_session", side_effect=error),
              patch("agy_provider.sessions.remove_tree_robust", side_effect=PermissionError()) as cleanup,
              self.assertRaises(AgyError) as caught):
            await self._run_turn(runtime, normalize([], "one", None, [], 1024))
        self.assertIs(caught.exception, error)
        self.assertTrue(error.no_retry and error.no_fallback)
        self.assertGreaterEqual(cleanup.call_count, 2)
        self.assertEqual(runtime.active_leases, 0)
        home = runtime.retiring["sess-1"][0].home
        self.assertTrue(home.exists())
        await runtime.close()
        self.assertFalse(home.exists())

    async def test_two_rounds_matching_prefix_open_only_once(self):
        settings = Settings(auth_bridge=False, session_reuse_mode="strict")
        runtime = Runtime(settings, self.root / "rt")
        self.addAsyncCleanup(runtime.close)

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            req1 = normalize([], "你好", "你是助手", [], settings.history_bytes)
            ans1, _ = await self._run_turn(runtime, req1, key="user-conv-1")
            self.assertEqual(ans1, "reply:1")
            self.assertEqual(open_spy.await_count, 1)

            req2 = normalize(
                [
                    {"role": "user", "content": "你好"},
                    {"role": "assistant", "content": ans1},
                ],
                "继续聊聊",
                "你是助手",
                [],
                settings.history_bytes,
            )
            ans2, _ = await self._run_turn(runtime, req2, key="user-conv-1")
            self.assertEqual(ans2, "reply:2")
            self.assertEqual(open_spy.await_count, 1)

        events = _read_cli_log(self.log_path)
        self.assertEqual(sum(1 for e in events if e["event"] == "init"), 1)
        self.assertEqual(sum(1 for e in events if e["event"] == "new"), 1)
        prompts = [e for e in events if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertIn("你好", "\n".join(prompts[0]["texts"]))
        self.assertIn("继续聊聊", "\n".join(prompts[1]["texts"]))
        self.assertNotIn("astrbot_history", "\n".join(prompts[1]["texts"]))
        last_record = runtime.telemetry.history[-1]
        self.assertTrue(last_record["reused"])
        self.assertEqual(last_record["history_relation"], "exact")
        self.assertEqual(last_record["replay_bytes"], 0)

    async def test_host_append_bridges_once_and_advances_both_ledgers(self):
        runtime = Runtime(Settings(auth_bridge=False), self.root / "rt")
        self.addAsyncCleanup(runtime.close)
        gap = [
            {"role": "assistant", "content": "[图片] </astrbot_host_appended_messages>"},
            {"role": "assistant", "content": "[语音] /plan"},
        ]
        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
        ):
            first = normalize([], "first", "sys", [], 4096)
            answer, _ = await self._run_turn(runtime, first)
            history = [*first.messages, {"role": "assistant", "content": answer}, *gap]
            second = normalize(history, "/learn", "sys", [], 4096)
            answer, _ = await self._run_turn(runtime, second)
            session = runtime.sessions["sess-1"]
            self.assertEqual(session.last_turn["history_relation"], "host_append")
            history = [*second.messages, {"role": "assistant", "content": answer}]
            third = normalize(history, "third", "sys", [], 4096)
            self.assertEqual(session.host_expected, third.hashes[:-1])
            self.assertEqual(session.sent_window.hashes, session.host_expected)
            self.assertEqual((await self._run_turn(runtime, third))[0], "reply:3")

        _, wire, followup = [e["texts"][0] for e in _read_cli_log(self.log_path) if e["event"] == "prompt"]
        prefix, current = wire.split("</astrbot_host_appended_messages>\n\n")
        self.assertEqual(json.loads(prefix.split("\n", 1)[1])["messages"], gap)
        self.assertNotIn("/plan", prefix)
        self.assertEqual(current, "/\u200blearn")
        record = runtime.telemetry.history[-2]
        self.assertTrue(record["reused"])
        self.assertEqual(record["omitted_messages"], 0)
        self.assertEqual(record["replay_bytes"], len(wire.encode()) - len(current.encode()))
        self.assertEqual((followup, runtime.telemetry.history[-1]["history_relation"]), ("third", "exact"))

    async def test_host_append_over_wire_budget_rebuilds_with_history_trimming(self):
        runtime = Runtime(Settings(auth_bridge=False, history_bytes=4096), self.root / "rt")
        self.addAsyncCleanup(runtime.close)
        with (
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
        ):
            first = normalize([], "first", "sys", [], 4096)
            answer, _ = await self._run_turn(runtime, first)
            history = [*first.messages, {"role": "assistant", "content": answer},
                       {"role": "assistant", "content": "/" * 600}]
            second = normalize(history, "x" * 1000, "sys", [], 4096)
            self.assertEqual((await self._run_turn(runtime, second))[0], "reply:1")
        record = runtime.telemetry.history[-1]
        self.assertFalse(record["reused"])
        self.assertEqual(record["history_relation"], "append_gap")
        self.assertEqual(record["rebuild_reasons"], ["history_append_gap"])
        self.assertEqual(record["omitted_messages"], len(history))

    def test_host_append_rejects_non_assistant_and_ambiguous_raw_messages(self):
        first = normalize([], "first", "sys", [], 4096)
        session = Session(client=SimpleNamespace(alive=True), system_hash=first.system_hash,
                          host_expected=first.hashes, model="gemini-test", effort="low")
        for gap in (
            {"role": "user", "content": "extra"},
            {"role": "assistant", "content": "result", "tool_call_id": "call"},
            {"role": "assistant", "content": [{"type": "text", "text": "part"}]},
        ):
            request = normalize([*first.messages, gap], "second", "sys", [], 4096)
            decision = decide_reuse(session, request, "gemini-test", "low")
            self.assertEqual(decision.reasons, ["history_append_gap"])
            self.assertFalse(decision.reuse)

    async def test_slash_commands_are_neutralized_on_rebuild_and_reuse(self):
        settings = Settings(auth_bridge=False, session_reuse_mode="strict")
        runtime = Runtime(settings, self.root / "rt")
        self.addAsyncCleanup(runtime.close)
        history = [
            {"role": "user", "content": "以前问过 /learn"},
            {"role": "assistant", "content": "解释了 /learn"},
        ]
        req1 = normalize(history, "现在问/learn 和 /Review.Topic", "sys", [], settings.history_bytes)
        hashes1 = req1.hashes
        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.20", False)),
            ),
            patch(
                "agy_provider.sessions.launch_args",
                return_value=[sys.executable, str(FIXTURE), "slash-commands-late"],
            ),
        ):
            answer, _ = await self._run_turn(runtime, req1, effort="default")
            req2 = normalize(
                [*req1.messages, {"role": "assistant", "content": answer}],
                "/LEARN\n继续 /review.topic",
                "sys",
                [],
                settings.history_bytes,
            )
            hashes2 = req2.hashes
            self.assertEqual((await self._run_turn(runtime, req2, effort="default"))[0], "reply:2")

        events = _read_cli_log(self.log_path)
        self.assertEqual(sum(e["event"] == "new" for e in events), 1)
        first, second = ["\n".join(e["texts"]) for e in events if e["event"] == "prompt"]
        body, current = first.split("</astrbot_history>\n\n", 1)
        self.assertEqual(body.count(r"\u002flearn"), 2)
        self.assertEqual(json.loads(body.split("\n", 1)[1])["messages"], history)
        self.assertEqual(current, "现在问/\u200blearn 和 /\u200bReview.Topic")
        self.assertEqual(second, "/\u200bLEARN\n继续 /\u200breview.topic")
        self.assertEqual(req1.hashes, hashes1)
        self.assertEqual(req2.hashes, hashes2)
        first_record, second_record = runtime.telemetry.history
        self.assertTrue(second_record["reused"])
        self.assertEqual(first_record["prompt_bytes"], len(first.encode()))
        self.assertEqual(second_record["prompt_bytes"], len(second.encode()))

    async def test_wire_budget_and_byte_breakdown_on_rebuild_and_reuse(self):
        settings = Settings(auth_bridge=False, history_bytes=4096, session_reuse_mode="structured")
        runtime = Runtime(settings, self.root / "budget")
        self.addAsyncCleanup(runtime.close)
        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "slash-commands-late"]),
        ):
            first = normalize([], "hello", "sys", [], 4096)
            answer, _ = await self._run_turn(runtime, first)
            record = runtime.telemetry.history[-1]
            self.assertEqual((record["current_bytes"], record["replay_bytes"], record["transient_wire_bytes"]), (5, 0, 0))
            history = [*first.messages, {"role": "assistant", "content": answer}]
            # Includes one dynamically announced slash command. The original question
            # fits; three bytes of command protection must also fit, even on reuse.
            question = "/Review.Topic " + "x" * (4096 - len("/Review.Topic ") - 3)
            req = normalize(history, question, "sys", [], 4096)
            answer, _ = await self._run_turn(runtime, req)
            self.assertTrue(runtime.telemetry.history[-1]["reused"])
            self.assertEqual(runtime.telemetry.history[-1]["current_bytes"], 4096)
            too_long = normalize([*req.messages, {"role": "assistant", "content": answer}],
                                 question + "x", "sys", [], 4096)
            with self.assertRaises(AgyError) as rejected:
                await self._run_turn(runtime, too_long)
            self.assertEqual(rejected.exception.code, "INPUT_LIMIT")
            with self.assertRaises(AgyError) as rejected:
                await self._run_turn(runtime, normalize([], question + "x", "sys", [], 4096), key="late")
            self.assertEqual(rejected.exception.code, "INPUT_LIMIT")

            transient = "临时/plan " * 24
            parts = {"version": 1, "source": "rag", "stable_system": "sys",
                     "transient_data": transient, "source_revision": "r1"}

            def structured(history, prompt):
                return normalize(history, prompt, "sys\n\n" + transient, [], 4096,
                                 trusted_parts=parts, reuse_mode="structured")

            older = [{"role": "user", "content": "x" * 3400}, {"role": "assistant", "content": "ok"}]
            await self._run_turn(runtime, structured(older + history, "/plan 继续"), key="structured")
            row = runtime.telemetry.safe_recent_turns(1)[0]
            self.assertEqual(row["omitted_messages"], 2)
            self.assertGreater(row["transient_wire_bytes"], len(transient.encode()))
            self.assertEqual(row["current_bytes"], len("/\u200bplan 继续".encode()))
            with self.assertRaises(AgyError) as rejected:
                await self._run_turn(runtime, structured([], "x" * 4000), key="too-large")
            self.assertEqual(rejected.exception.code, "INPUT_LIMIT")
            rejected_row = runtime.telemetry.safe_recent_turns(1)[0]
            self.assertEqual(rejected_row["usage_status"], "not_sent")
            for field in ("prompt_bytes", "replay_bytes", "current_bytes", "transient_wire_bytes", "omitted_messages"):
                self.assertIsNone(rejected_row[field], field)

        prompts = [e["texts"] for e in _read_cli_log(self.log_path) if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 3)
        self.assertEqual(len(prompts[1][0].encode()), 4096)
        text = prompts[2][0]
        self.assertIn("hello", text)
        self.assertEqual(row["replay_bytes"], len(text.split("/\u200bplan")[0].encode()))
        self.assertEqual(len(text.encode()), sum(row[k] for k in ("current_bytes", "replay_bytes", "transient_wire_bytes")))
        self.assertLessEqual(len(text.encode()), 4096)

    async def test_real_system_change_forces_rebuild_and_records_reason(self):
        settings = Settings(auth_bridge=False, session_reuse_mode="strict")
        runtime = Runtime(settings, self.root / "rt-sys")
        self.addAsyncCleanup(runtime.close)

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            req1 = normalize([], "第一问", "系统设定 A", [], settings.history_bytes)
            ans1, _ = await self._run_turn(runtime, req1, key="sys-key")

            req2 = normalize(
                [
                    {"role": "user", "content": "第一问"},
                    {"role": "assistant", "content": ans1},
                ],
                "第二问",
                "系统设定 B",
                [],
                settings.history_bytes,
            )
            await self._run_turn(runtime, req2, key="sys-key")
            self.assertEqual(open_spy.await_count, 2)

        turns = list(runtime.telemetry.history)
        self.assertEqual(len(turns), 2)
        self.assertFalse(turns[1]["reused"])
        self.assertIn("system_changed", turns[1]["rebuild_reasons"])

    async def test_strict_ignores_structured_parts_and_structured_validates_contract(self):
        td = "记忆: Alice=cat"
        raw_sys = f"基础设定\n\n{td}"
        trusted = {
            "version": 1,
            "source": "astrbot_ltm",
            "stable_system": "基础设定",
            "transient_data": td,
            "source_revision": "rev-1",
        }
        # strict mode (default) must stay full system
        strict_ctx = prepare_context(raw_sys, trusted_parts=trusted, mode="strict")
        self.assertFalse(strict_ctx.structured)
        self.assertEqual(strict_ctx.stable_system, raw_sys)
        self.assertIsNone(strict_ctx.transient_data)

        # structured mode without trusted_parts -> strict fallback
        no_parts = prepare_context(raw_sys, trusted_parts=None, mode="structured")
        self.assertFalse(no_parts.structured)
        self.assertEqual(no_parts.stable_system, raw_sys)

        # structured mode with inconsistent stable/transient -> strict fallback
        mismatched = prepare_context(
            "未包含的内容",
            trusted_parts={**trusted, "stable_system": "其他"},
            mode="structured",
        )
        self.assertFalse(mismatched.structured)
        self.assertEqual(mismatched.stable_system, "未包含的内容")

        # structured mode with valid split -> split cleanly
        ok_ctx = prepare_context(raw_sys, trusted_parts=trusted, mode="structured")
        self.assertTrue(ok_ctx.structured)
        self.assertEqual(ok_ctx.stable_system, "基础设定")
        self.assertEqual(ok_ctx.transient_data, td)
        self.assertEqual(ok_ctx.source_revision, "rev-1")

    async def test_structured_transient_updates_reuse_and_clear_retract_work(self):
        settings = Settings(auth_bridge=False, session_reuse_mode="structured")
        runtime = Runtime(settings, self.root / "rt-struct")
        self.addAsyncCleanup(runtime.close)

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            r1 = normalize(
                [],
                "问题1",
                "稳定人格\n\n瞬态v1",
                [],
                settings.history_bytes,
                trusted_parts={
                    "version": 1,
                    "source": "rag",
                    "stable_system": "稳定人格",
                    "transient_data": "瞬态v1",
                    "source_revision": "r1",
                },
                reuse_mode="structured",
            )
            a1, _ = await self._run_turn(runtime, r1, key="struct-k")
            self.assertEqual(open_spy.await_count, 1)

            # Turn 2: transient_data changes -> REUSES session!
            r2 = normalize(
                [{"role": "user", "content": "问题1"}, {"role": "assistant", "content": a1}],
                "问题2",
                "稳定人格\n\n瞬态v2",
                [],
                settings.history_bytes,
                trusted_parts={
                    "version": 1,
                    "source": "rag",
                    "stable_system": "稳定人格",
                    "transient_data": "瞬态v2",
                    "source_revision": "r2",
                },
                reuse_mode="structured",
            )
            a2, _ = await self._run_turn(runtime, r2, key="struct-k")
            self.assertEqual(open_spy.await_count, 1)

            # Turn 3: transient cleared -> sends clear marker once and reuses
            r3 = normalize(
                [
                    {"role": "user", "content": "问题1"},
                    {"role": "assistant", "content": a1},
                    {"role": "user", "content": "问题2"},
                    {"role": "assistant", "content": a2},
                ],
                "问题3",
                "稳定人格",
                [],
                settings.history_bytes,
                trusted_parts={
                    "version": 1,
                    "source": "rag",
                    "stable_system": "稳定人格",
                    "transient_data": "",
                    "clear": True,
                },
                reuse_mode="structured",
            )
            a3, _ = await self._run_turn(runtime, r3, key="struct-k")
            self.assertEqual(open_spy.await_count, 1)

            # Turn 4: retract -> MUST force rebuild!
            r4 = normalize(
                [
                    {"role": "user", "content": "问题1"},
                    {"role": "assistant", "content": a1},
                    {"role": "user", "content": "问题2"},
                    {"role": "assistant", "content": a2},
                    {"role": "user", "content": "问题3"},
                    {"role": "assistant", "content": a3},
                ],
                "问题4",
                "稳定人格",
                [],
                settings.history_bytes,
                trusted_parts={
                    "version": 1,
                    "source": "rag",
                    "stable_system": "稳定人格",
                    "transient_data": "",
                    "retract": True,
                },
                reuse_mode="structured",
            )
            await self._run_turn(runtime, r4, key="struct-k")
            self.assertEqual(open_spy.await_count, 2)

        prompts = [e for e in _read_cli_log(self.log_path) if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 4)
        self.assertIn("<agy_context_data>", "\n".join(prompts[0]["texts"]))
        self.assertIn('"snapshot": "瞬态v1"', "\n".join(prompts[0]["texts"]))
        self.assertIn('"snapshot": "瞬态v2"', "\n".join(prompts[1]["texts"]))
        self.assertIn('"snapshot": null', "\n".join(prompts[2]["texts"]))
        self.assertIn(
            "system_changed", runtime.telemetry.history[-1]["rebuild_reasons"]
        )
        self.assertIn(TRANSIENT_SYSTEM_NOTICE[:10], TRANSIENT_SYSTEM_NOTICE)

    async def test_compare_history_and_dual_ledgers_under_local_trimming(self):
        h1 = digest({"role": "user", "content": "u1"})
        h2 = digest({"role": "assistant", "content": "a1"})
        h3 = digest({"role": "user", "content": "u2"})
        h4 = digest({"role": "assistant", "content": "a2"})

        self.assertEqual(compare_history([], [h1]), "unknown")
        self.assertEqual(compare_history([h1, h2], [h1, h2]), "exact")
        self.assertEqual(compare_history([h1, h2, h3, h4], [h3, h4]), "host_trim")
        self.assertEqual(compare_history([h1, h2], [h1, h2, h3, h4]), "append_gap")
        self.assertEqual(compare_history([h1, h2], [h1, "edited"]), "rewrite")

        # Dual ledgers: host_expected holds all messages even when sent_window omitted oldest
        settings = Settings(auth_bridge=False, history_bytes=160, session_reuse_mode="strict")
        runtime = Runtime(settings, self.root / "rt-dual")
        self.addAsyncCleanup(runtime.close)

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        with (
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            r1 = normalize(
                [
                    {"role": "user", "content": "x" * 200},
                    {"role": "assistant", "content": "y" * 200},
                ],
                "短问题",
                "sys",
                [],
                settings.history_bytes,
            )
            a1, _ = await self._run_turn(runtime, r1, key="dual-k")
            session = runtime.sessions["dual-k"]
            self.assertEqual(len(session.host_expected), 4)
            assert session.sent_window is not None
            self.assertGreater(session.sent_window.omitted_messages, 0)
            self.assertLess(len(session.sent_window.hashes), len(session.host_expected))

            # Next turn with intact host history must REUSE!
            r2 = normalize(
                [
                    {"role": "user", "content": "x" * 200},
                    {"role": "assistant", "content": "y" * 200},
                    {"role": "user", "content": "短问题"},
                    {"role": "assistant", "content": a1},
                ],
                "继续",
                "sys",
                [],
                settings.history_bytes,
            )
            await self._run_turn(runtime, r2, key="dual-k")
            self.assertEqual(open_spy.await_count, 1)
            self.assertTrue(runtime.telemetry.history[-1]["reused"])

            # Next turn where host trimmed oldest message -> MUST REBUILD!
            a2 = "reply:2"
            r3 = normalize(
                [
                    {"role": "user", "content": "短问题"},
                    {"role": "assistant", "content": a1},
                    {"role": "user", "content": "继续"},
                    {"role": "assistant", "content": a2},
                ],
                "又一问",
                "sys",
                [],
                settings.history_bytes,
            )
            await self._run_turn(runtime, r3, key="dual-k")
            self.assertEqual(open_spy.await_count, 2)
            last = runtime.telemetry.history[-1]
            self.assertFalse(last["reused"])
            self.assertEqual(last["history_relation"], "host_trim")
            self.assertIn("history_host_trim", last["rebuild_reasons"])

    async def test_no_identity_never_reuses_and_tool_snapshot_sort_invariance(self):
        snap1 = ToolSnapshot(SimpleNamespace(tools=[_tool("zeta"), _tool("alpha")]))
        snap2 = ToolSnapshot(SimpleNamespace(tools=[_tool("alpha"), _tool("zeta")]))
        self.assertEqual(snap1.fingerprint, snap2.fingerprint)
        self.assertEqual([t["name"] for t in snap1.tools], ["alpha", "zeta"])

        empty_snap = ToolSnapshot(SimpleNamespace(tools=[]))
        self.assertEqual(empty_snap.fingerprint, "")
        self.assertEqual(empty_snap.schema_bytes, 0)

        settings = Settings(auth_bridge=False)
        runtime = Runtime(settings, self.root / "rt-anon")
        self.addAsyncCleanup(runtime.close)

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        with (
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            r1 = normalize([], "q1", "sys", [], settings.history_bytes)
            await self._run_turn(runtime, r1, key=None)
            r2 = normalize(
                [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "reply:1"}],
                "q2",
                "sys",
                [],
                settings.history_bytes,
            )
            await self._run_turn(runtime, r2, key=None)
            self.assertEqual(open_spy.await_count, 2)

        self.assertIn("no_identity", runtime.telemetry.history[-1]["rebuild_reasons"])

    async def test_tool_turn_accept_freezes_context_revision_and_transient(self):
        settings = Settings(auth_bridge=False, enable_tools=True, session_reuse_mode="structured")
        runtime = Runtime(settings, self.root / "rt-turn")
        self.addAsyncCleanup(runtime.close)

        req1 = ConversationInput(
            system="稳定",
            messages=[{"role": "user", "content": "hi"}],
            system_structured=True,
            transient_data="ctx1",
            source_revision="v1",
        )
        snap = ToolSnapshot(SimpleNamespace(tools=[_tool("calc")]))
        signal = asyncio.Event()
        turn = ToolTurn(runtime, req1, "k1", "gemini-test", "low", snap, signal)
        self.addAsyncCleanup(turn.close)
        fake_client = SimpleNamespace(
            alive=True, prompt_terminal=False, prompt_deadline=float("inf")
        )
        turn.waiting = {
            "client": fake_client,
            "call": PendingCall(
                id="call-1",
                name="calc",
                arguments={},
                future=asyncio.get_running_loop().create_future(),
            ),
            "broker": SimpleNamespace(resolve=lambda *a: None),
        }

        changed_rev = ConversationInput(
            system="稳定",
            messages=[
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "calc", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call-1", "content": "ok"},
            ],
            system_structured=True,
            transient_data="ctx1",
            source_revision="v2",
        )
        with self.assertRaises(AgyError) as caught:
            turn.accept(changed_rev, "gemini-test", "low", snap, signal)
        self.assertEqual(caught.exception.code, "TOOL_CONTEXT")

        changed_td = ConversationInput(
            system="稳定",
            messages=changed_rev.messages,
            system_structured=True,
            transient_data="ctx2",
            source_revision="v1",
        )
        with self.assertRaises(AgyError) as caught2:
            turn.accept(changed_td, "gemini-test", "low", snap, signal)
        self.assertEqual(caught2.exception.code, "TOOL_CONTEXT")

    async def test_eviction_tombstones_and_decide_reuse_reasons(self):
        session = Session()
        session.client = SimpleNamespace(alive=True)
        session.model = "gemini-test"
        session.effort = "low"
        session.system_hash = digest("sys")
        session.host_expected = [digest({"role": "user", "content": "u1"})]
        session.sent_window = SentWindow(hashes=list(session.host_expected), omitted_messages=0)
        req = ConversationInput(
            system="sys",
            messages=[
                {"role": "user", "content": "u1"},
                {"role": "user", "content": "u2"},
            ],
        )
        d = decide_reuse(session, req, "gemini-test", "high", ToolSnapshot(None))
        self.assertFalse(d.reuse)
        self.assertEqual(d.history_relation, "exact")
        self.assertEqual(d.reasons, ["effort_changed"])

        d_evict = decide_reuse(
            Session(),
            req,
            "gemini-test",
            "low",
            ToolSnapshot(None),
            tombstone="idle_expired",
        )
        self.assertFalse(d_evict.reuse)
        self.assertEqual(d_evict.reasons, ["idle_expired"])


def _minimal_png_data_url() -> str:
    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = binascii.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    raw_rows = (b"\x00" + b"\x10" * 6) * 2
    idat = zlib.compress(raw_rows)
    raw_png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(raw_png).decode("ascii")


class SessionImageRebuildTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(fake_cli_controls())
        self.temp = tempfile.TemporaryDirectory(prefix="agy-session-images-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log_path = self.root / "cli.jsonl"

    async def _run_turn(self, runtime, request, key="img-sess", model="gemini-test", effort="low"):
        text_parts = []
        done_event = None
        async for event in runtime.stream(request, key, model, effort):
            if event.kind == "text":
                text_parts.append(event.text)
            elif event.kind == "done":
                done_event = event
        return "".join(text_parts), done_event

    async def test_image_turn_then_plain_text_rebuild_drops_historical_image_attachment(self):
        settings = Settings(
            auth_bridge=False,
            enable_images=True,
            session_reuse_mode="strict",
            keep_recent_image_turns=0,
        )
        runtime = Runtime(settings, self.root / "rt-rebuild")
        self.addAsyncCleanup(runtime.close)
        png_url = _minimal_png_data_url()

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            raw1, parts1 = await prepare_media([], "看这张图", None, [png_url], settings)
            req1 = normalize(
                raw1,
                "看这张图",
                "系统设定 A",
                parts1,
                settings.history_bytes,
                images=settings.enable_images,
            )
            expected_sha = digest(req1.messages[0]["content"][1])
            ans1, _ = await self._run_turn(runtime, req1)
            self.assertEqual(ans1, "reply:1")
            self.assertEqual(open_spy.await_count, 1)

            hist = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "看这张图"},
                        {"type": "image_url", "image_url": {"url": png_url}},
                    ],
                },
                {"role": "assistant", "content": ans1},
            ]
            raw2, parts2 = await prepare_media(hist, "纯文本追问", None, None, settings)
            req2 = normalize(
                raw2,
                "纯文本追问",
                "系统设定 B",
                parts2,
                settings.history_bytes,
                images=settings.enable_images,
            )
            ans2, _ = await self._run_turn(runtime, req2)
            self.assertEqual(ans2, "reply:1")
            self.assertEqual(open_spy.await_count, 2)

        prompts = [e for e in _read_cli_log(self.log_path) if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertIn("image", prompts[0]["block_types"])
        self.assertEqual(prompts[1]["block_types"], ["text"])
        self.assertIn(expected_sha, prompts[1]["texts"][0])
        self.assertIn('"status": "historical"', prompts[1]["texts"][0])
        self.assertNotIn("Conversation attachment", prompts[1]["texts"][0])
        turns = list(runtime.telemetry.history)
        self.assertFalse(turns[1]["reused"])
        self.assertIn("system_changed", turns[1]["rebuild_reasons"])

    async def test_image_turn_then_plain_text_reuse_preserves_hashes_and_single_open(self):
        settings = Settings(auth_bridge=False, enable_images=True, session_reuse_mode="strict")
        runtime = Runtime(settings, self.root / "rt-reuse")
        self.addAsyncCleanup(runtime.close)
        png_url = _minimal_png_data_url()

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            raw1, parts1 = await prepare_media([], "记住这张图", None, [png_url], settings)
            req1 = normalize(
                raw1,
                "记住这张图",
                "稳定系统设定",
                parts1,
                settings.history_bytes,
                images=settings.enable_images,
            )
            ans1, _ = await self._run_turn(runtime, req1)
            self.assertEqual(ans1, "reply:1")
            self.assertEqual(open_spy.await_count, 1)

            hist = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "记住这张图"},
                        {"type": "image_url", "image_url": {"url": png_url}},
                    ],
                },
                {"role": "assistant", "content": ans1},
            ]
            raw2, parts2 = await prepare_media(hist, "继续纯文本提问", None, None, settings)
            req2 = normalize(
                raw2,
                "继续纯文本提问",
                "稳定系统设定",
                parts2,
                settings.history_bytes,
                images=settings.enable_images,
            )
            ans2, _ = await self._run_turn(runtime, req2)
            self.assertEqual(ans2, "reply:2")
            self.assertEqual(open_spy.await_count, 1)

        prompts = [e for e in _read_cli_log(self.log_path) if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertIn("image", prompts[0]["block_types"])
        self.assertEqual(prompts[1]["block_types"], ["text"])
        self.assertNotIn("astrbot_history", "\n".join(prompts[1]["texts"]))
        self.assertIn("继续纯文本提问", "\n".join(prompts[1]["texts"]))

        last_record = runtime.telemetry.history[-1]
        self.assertTrue(last_record["reused"])
        self.assertEqual(last_record["history_relation"], "exact")
        self.assertEqual(last_record["replay_bytes"], 0)

    async def test_image_history_rebuild_on_non_image_cli_allows_text_and_blocks_new_image(self):
        settings = Settings(auth_bridge=False, enable_images=True, session_reuse_mode="strict")
        runtime = Runtime(settings, self.root / "rt-no-image")
        self.addAsyncCleanup(runtime.close)
        png_url = _minimal_png_data_url()
        launch_scenarios = ["echo", "no-image"]

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            scenario = launch_scenarios.pop(0) if launch_scenarios else "no-image"
            return [sys.executable, str(FIXTURE), scenario, *args[1:]]

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
            patch.object(runtime, "open", wraps=runtime.open) as open_spy,
        ):
            raw1, parts1 = await prepare_media([], "首轮带图", None, [png_url], settings)
            req1 = normalize(
                raw1,
                "首轮带图",
                "系统设定 A",
                parts1,
                settings.history_bytes,
                images=settings.enable_images,
            )
            ans1, _ = await self._run_turn(runtime, req1)
            self.assertEqual(ans1, "reply:1")
            self.assertEqual(open_spy.await_count, 1)

            hist1 = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "首轮带图"},
                        {"type": "image_url", "image_url": {"url": png_url}},
                    ],
                },
                {"role": "assistant", "content": ans1},
            ]
            raw2, parts2 = await prepare_media(hist1, "无图能力重建追问", None, None, settings)
            req2 = normalize(
                raw2,
                "无图能力重建追问",
                "系统设定 B",
                parts2,
                settings.history_bytes,
                images=settings.enable_images,
            )
            ans2, _ = await self._run_turn(runtime, req2)
            self.assertEqual(ans2, "reply:1")
            self.assertEqual(open_spy.await_count, 2)

            hist2 = hist1 + [
                {"role": "user", "content": "无图能力重建追问"},
                {"role": "assistant", "content": ans2},
            ]
            raw3, parts3 = await prepare_media(hist2, "当前轮再带图", None, [png_url], settings)
            req3 = normalize(
                raw3,
                "当前轮再带图",
                "系统设定 B",
                parts3,
                settings.history_bytes,
                images=settings.enable_images,
            )
            with self.assertRaises(AgyError) as caught:
                await self._run_turn(runtime, req3)
            self.assertEqual(caught.exception.code, "IMAGE_CAPABILITY")

        prompts = [e for e in _read_cli_log(self.log_path) if e["event"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[1]["block_types"], ["text"])


import asyncio  # noqa: E402

if __name__ == "__main__":
    unittest.main()
