"""跨进程恢复、干净挂起、身份失效和目录安全的离线回归。"""

import asyncio
import importlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import astrbot_stub
from tests.fixture_env import fake_cli_controls
from tests.test_tools_mode import _load_provider_module, _tool

from agy_provider import session_resume
from agy_provider.config import Settings
from agy_provider.errors import AgyError, classified_error
from agy_provider.messages import digest, normalize
from agy_provider.models import select
from agy_provider.onboarding import Onboarding
from agy_provider.process import LaunchInfo
from agy_provider.session_admin import rebuild_session, session_snapshot
from agy_provider.session_policy import check_persisted_reuse, match_persisted_binding
from agy_provider.session_resume import (
    MAX_HOST_EXPECTED_HASHES, RESUME_TTL_SECONDS, PersistedSessionRecord, ResumeStore, SlotLease,
    current_epoch, ensure_strict_settings, file_sha256, is_safe_session_id, is_safe_slot_id, is_sha256_hex,
    rotate_epoch, scrub_auth_file, verify_persisted_home,
)
from agy_provider.sessions import Runtime, Session
from agy_provider.tool_turn import chat_events
from agy_provider.tools import PendingCall, ToolSnapshot
from agy_provider.transport import AcpClient, Event, _extract_tier_id

KEY = digest(["宿主会话", "对话编号"])
IDENTITY = ("fake", 1, 2, 3, 4, 5)
INFO = LaunchInfo("fake", "1.6.1", False, identity=IDENTITY)
FIXTURE = Path(__file__).with_name("fake_cli.py")
AUTH_NAME = "antigravity-oauth-token"


def message(role, content):
    return {"role": role, "content": content}


def request(history=(), prompt="合成输入", system="合成人格"):
    return normalize(list(history), prompt, system, [], 160000)


def snapshot(name="lookup"):
    return ToolSnapshot(SimpleNamespace(tools=[_tool(name)]))


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.log = self.root / "events.jsonl"
        self.enterContext(fake_cli_controls())
        self.enterContext(patch.dict(os.environ, {
            "AGY_TEST_LOG": str(self.log), "FAKE_CLI_RESUME_MODE": "ok",
        }))
        self.enterContext(patch("agy_provider.sessions.discover", return_value=INFO))
        self.binary = self.enterContext(patch(
            "agy_provider.sessions.configured_binary_identity", return_value=IDENTITY,
        ))
        self.enterContext(patch("agy_provider.sessions.launch_args", return_value=[
            sys.executable, str(FIXTURE), "echo",
        ]))
        self.settings = Settings(auth_bridge=False, enable_tools=True, experimental_session_resume=True)
        self.history = [message("user", "合成输入"), message("assistant", "reply:1")]

    def runtime(self, *, identity="instance", **options):
        runtime = Runtime(
            replace(self.settings, **options), self.root / "namespace",
            instance_identity=identity, data_root=self.root,
        )
        self.addAsyncCleanup(runtime.close)
        return runtime

    def events(self, kind):
        return [obj for obj in map(json.loads, self.log.read_text(encoding="utf-8").splitlines())
                if obj["event"] == kind]

    async def turn(self, runtime, req=None, *, key=KEY, model="gemini-test", effort="high",
                   tools=None, provider_id="合成提供商", **kwargs):
        events = [e async for e in runtime.stream(
            req or request(), key, model, effort, tools, provider_id=provider_id, **kwargs,
        )]
        self.assertEqual(events[-1].kind, "done")
        return runtime.sessions.get(key)

    async def suspend(self, **kwargs):
        runtime = self.runtime()
        session = await self.turn(runtime, **kwargs)
        home = session.home
        self.assertTrue(session.resume_clean)
        self.assertIsNone(runtime.resume_store.get(KEY))
        await runtime.close()
        self.assertTrue(home.exists())
        self.assertFalse(runtime._active_resume_slots)
        self.assertIsNotNone(runtime.resume_store.get(KEY))
        return home

    async def test_default_disabled_no_identity_and_temporary(self):
        self.assertFalse(Settings.from_dict({}).experimental_session_resume)
        for value in (1, "true", None):
            with self.assertRaises(AgyError):
                Settings.from_dict({"experimental_session_resume": value})
        for options, key in (({"experimental_session_resume": False}, KEY),
                             ({"identity": None}, KEY), ({}, None)):
            runtime = self.runtime(**options)
            with patch.object(runtime, "try_resume") as resume:
                await self.turn(runtime, key=key)
                resume.assert_not_called()
            await runtime.close()
            self.assertFalse(runtime.resume_root.exists())
        home = await self.suspend()
        await self.runtime(experimental_session_resume=False).initialize_resume()
        self.assertFalse(home.parent.exists())

    async def test_restart_restores_model_effort_and_new_broker_without_replay(self):
        first = self.runtime()
        tools = snapshot()
        session = await self.turn(first, tools=tools, model="opaque-id", effort="medium")
        broker, home = session.broker, session.home
        endpoint = broker.server.sockets[0].getsockname()
        broker.seen.add(("str", "old"))
        self.assertIsNone(first.resume_store.get(KEY))
        await first.close()
        self.assertEqual(len(self.events("close")), 1)
        index = first.resume_store.index.read_text(encoding="utf-8")
        for private in ("宿主会话", "对话编号", "合成输入", "合成人格", "合成提供商", "reply:1", "lookup"):
            self.assertNotIn(private, json.dumps(json.loads(index), ensure_ascii=False))
        os.environ["FAKE_CLI_RESUME_MODE"] = "snake"
        second = self.runtime()
        self.assertNotEqual(first.root, second.root)
        with patch("agy_provider.sessions.select", wraps=select) as choose:
            restored = await self.turn(second, request(self.history, "/review"), tools=tools,
                                       model="opaque-id", effort="medium")
            choose.assert_awaited_once()
        self.assertEqual(restored.home, home)
        self.assertEqual(restored.turn_counter, 2)
        self.assertEqual(len(restored.sent_window.hashes), 4)
        self.assertFalse(restored.broker.seen)
        self.assertIsNot(restored.broker, broker)
        self.assertNotEqual(endpoint, restored.broker.server.sockets[0].getsockname())
        if broker.transport.tcp:
            self.assertTrue(broker.transport.token != restored.broker.transport.token)
        self.assertEqual(len(self.events("new")), 1)
        self.assertEqual(self.events("resume")[0]["servers"], 1)
        self.assertTrue(self.events("resume")[0]["cwd_ok"])
        self.assertEqual([e["value"] for e in self.events("config")][-2:], ["opaque-id", "medium"])
        self.assertIn("review", restored.client.available_commands)
        self.assertEqual(second.telemetry.history[-1]["replay_bytes"], 0)
        self.assertTrue(second.telemetry.history[-1]["reused"])
        self.assertFalse(self.events("prompt")[-1]["replay"])
        self.assertIsNone(second.resume_store.get(KEY))
        self.assertIn("opaque-id", second.model_cache)

    async def test_idle_and_pool_eviction_can_resume(self):
        for reason in ("idle_expired", "pool_evicted"):
            with self.subTest(reason=reason):
                runtime = self.runtime(max_sessions=1)
                session = await self.turn(runtime)
                home = session.home
                if reason == "pool_evicted":
                    await self.turn(runtime, key=digest("另一个会话"))
                else:
                    await runtime._retire(KEY, session, reason)
                self.assertIsNotNone(runtime.resume_store.get(KEY))
                restored = await self.turn(runtime, request(self.history))
                self.assertEqual(restored.home, home)
                self.assertEqual(restored.turn_counter, 2)
                await runtime.close()
        self.assertEqual(len(self.events("resume")), 2)

    async def test_resume_receipt_protocol_and_close_timeout(self):
        client = AcpClient(Settings())
        self.assertFalse(client.supports_resume or client.supports_close)
        for stage in ("session/close", "session/resume"):
            self.assertEqual(classified_error("AUTH", stage=stage).rpc_stage, stage)
        for tier in ("", " ", "a" * 129, 1, None, []):
            self.assertIsNone(_extract_tier_id({"_meta": {"antigravity": {"tier": {"id": tier}}}}))
        for invalid in (None, [], {}, {"configOptions": {}}, {"sessionId": "other", "configOptions": []}):
            with patch.object(client, "request", return_value=invalid), self.assertRaises(AgyError) as caught:
                await client.resume_session("sid", self.root)
            self.assertEqual(caught.exception.code, "PROTOCOL")
        client._pending_commands = {"sid": frozenset({"review"}), "unrelated": frozenset({"x"})}
        previous = client.context_usage
        with patch.object(client, "request", return_value={"configOptions": []}) as send:
            await client.resume_session("sid", self.root, [{"name": "astrbot"}])
            send.assert_awaited_once_with("session/resume", {
                "sessionId": "sid", "cwd": str(self.root), "mcpServers": [{"name": "astrbot"}],
            }, client.settings.startup_timeout)
        self.assertTrue(client._commands_received.is_set())
        self.assertFalse(client._pending_commands)
        self.assertIsNot(client.context_usage, previous)
        client.proc = SimpleNamespace(returncode=None)

        async def blocked(*args):
            await asyncio.Event().wait()

        with patch.object(client, "request", side_effect=blocked) as send:
            self.assertEqual(await client.close_session(), "unsupported")
            send.assert_not_called()
            client.supports_close = True
            self.assertEqual(await asyncio.wait_for(client.close_session(0.01), 1), "failed")
            send.assert_awaited_once_with("session/close", {"sessionId": "sid"}, 0.01)
        with patch.object(client, "request", return_value={}):
            self.assertEqual(await client.close_session(), "closed")

    async def test_record_validation_and_binding_priority(self):
        await self.suspend()
        record = self.runtime().resume_store.get(KEY)
        raw = record.to_dict()
        self.assertEqual(PersistedSessionRecord.from_dict(raw), record)
        for field in raw:
            with self.subTest(field=field):
                invalid = {**raw, field: {}}
                self.assertIsNone(PersistedSessionRecord.from_dict(invalid))
                del invalid[field]
                self.assertIsNone(PersistedSessionRecord.from_dict(invalid))
        for field, value in (
            ("schema_version", True), ("session_key", "原始编号"), ("host_expected", []),
            ("host_expected", ["原文"]), ("sent_window_hashes", [digest(0)] * 4097),
            ("auth_bridge", 1), ("turn_counter", False), ("turn_counter", 0),
            ("cli_identity", ["x"] * 6), ("cli_identity", ["x", 1]),
            ("sent_window_omitted", -1), ("updated_at", float("nan")),
            ("expires_at", float("inf")), ("instance_identity", "x" * 129),
            ("acp_session_id", ".."), ("slot_id", "slot-../outside"), ("extra", "多余字段"),
        ):
            with self.subTest(field=field):
                self.assertIsNone(PersistedSessionRecord.from_dict({**raw, field: value}))
        expected = dict(
            expected_provider_hash=record.provider_id_hash, expected_instance_identity=record.instance_identity,
            expected_session_key=KEY, expected_auth_epoch=record.auth_epoch,
            expected_auth_bridge=record.auth_bridge, expected_cli_identity=IDENTITY,
            expected_cli_version=INFO.version, expected_policy_fingerprint=record.policy_fingerprint,
            expected_agents_md_hash=record.agents_md_hash, now=time.time(),
        )
        self.assertIsNone(match_persisted_binding(record, **expected))
        for field, value, reason in (
            ("expected_agents_md_hash", None, "agents_tampered"),
            ("expected_policy_fingerprint", "", "policy_changed"),
            ("expected_cli_identity", None, "cli_changed"),
            ("expected_auth_bridge", True, "auth_changed"),
            ("expected_session_key", "", "identity_mismatch"),
            ("now", record.expires_at, "expired"),
        ):
            expected[field] = value
            self.assertEqual(match_persisted_binding(record, **expected), reason)

    async def test_lru_pruning_orphans_and_atomic_consumption(self):
        home = await self.suspend()
        store = ResumeStore(home.parent, max_slots=2)
        original = store.get(KEY)
        slots = []
        for i in (1, 2):
            slot, path, lease = store.allocate_slot()
            lease.release()
            slots.append(slot)
            (path / "agy").mkdir()
            (path / "workspace").mkdir()
            record = replace(original, slot_id=slot, session_key=digest(i),
                             updated_at=original.updated_at + i)
            evicted = store.save(record, protected_slots={home.name})
        self.assertEqual(evicted, slots[:1])
        self.assertFalse((home.parent / slots[0]).exists())
        self.assertTrue(home.exists())
        other = ResumeStore(home.parent)
        self.assertIsNotNone(other.get(KEY))
        results = await asyncio.gather(*(
            asyncio.to_thread(s.delete, KEY, delete_dir=False, slot_id=home.name)
            for s in (store, other)
        ))
        self.assertEqual(sorted(results), [False, True])
        now = time.time() + 3
        self.assertEqual(store.prune_expired(active_slots={home.name}, now=now), 0)
        self.assertEqual(store.prune_expired(now=now), 1)
        self.assertFalse(home.exists())
        self.assertEqual(store.prune_expired(now=now + RESUME_TTL_SECONDS), 1)
        self.assertFalse(list(store.root.glob("slot-*")))

    async def test_corrupt_index_and_epoch_fail_closed(self):
        home = await self.suspend()
        store = ResumeStore(home.parent)
        if os.name == "posix":
            for path, expected in ((home, 0o700), (home.parent, 0o700), (store.index, 0o600),
                                   (self.root / "auth-epoch-v1.json", 0o600)):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), expected)
        for invalid in ("{", "null", '{"schema_version":2,"records":{}}'):
            store.index.write_text(invalid, encoding="utf-8")
            self.assertIsNone(store.get(KEY))
            self.assertEqual(json.loads(store.index.read_text(encoding="utf-8"))["records"], {})
        store.prune_expired()
        self.assertFalse(home.exists())
        epoch = current_epoch(self.root)
        for invalid in ("{}", "{", " " * 1025, '{"epoch":"xyz"}'):
            (self.root / "auth-epoch-v1.json").write_text(invalid, encoding="utf-8")
            new = current_epoch(self.root)
            self.assertNotEqual(epoch, new)
            self.assertEqual(current_epoch(self.root), new)
            epoch = new

    async def test_delayed_retirement_preserves_new_binding(self):
        first, second = self.runtime(), self.runtime()
        old = await self.turn(first)
        old_home = old.home
        closed, proceed = asyncio.Event(), asyncio.Event()
        discard = first.discard_persisted

        async def delayed(*args, **kwargs):
            closed.set()
            await proceed.wait()
            await discard(*args, **kwargs)

        with patch.object(first, "discard_persisted", delayed):
            retirement = first._retire(KEY, old, "manual_rebuild")
            try:
                await asyncio.wait_for(closed.wait(), 5)
                self.assertFalse(old_home.exists())
                current = await self.turn(second)
                home, record = current.home, current.resume_pending_record
                await second.close()
                self.assertFalse(second._active_resume_slots)
            finally:
                proceed.set()
                await retirement
        self.assertEqual(first.resume_store.get(KEY), record)
        self.assertTrue(home.is_dir())
        await first.discard_persisted(KEY, max_updated_at=record.updated_at - 1)
        self.assertEqual(first.resume_store.get(KEY), record)
        self.assertTrue(home.is_dir())
        await first.discard_persisted(KEY, max_updated_at=record.updated_at)
        self.assertFalse(home.exists())

    async def test_cleared_checkpoint_revokes_owned_slot(self):
        runtime = self.runtime()
        session = await self.turn(runtime)
        home = session.home
        runtime.resume_store.save(session.resume_pending_record)
        session.clear_checkpoint()
        await session.close()
        self.assertFalse(home.exists())
        self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_cancelled_discard_joins_worker_before_new_save(self):
        home = await self.suspend()
        runtime = self.runtime()
        store = runtime.resume_store
        record = store.get(KEY)
        started, finished = asyncio.Event(), threading.Event()
        proceed = threading.Event()
        loop = asyncio.get_running_loop()
        delete = store.delete

        def delayed(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            if not proceed.wait(5):
                raise AssertionError("未收到继续删除信号。")
            result = delete(*args, **kwargs)
            finished.set()
            return result

        with patch.object(store, "delete", delayed):
            task = asyncio.create_task(runtime.discard_persisted(KEY))
            try:
                await asyncio.wait_for(started.wait(), 5)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
            finally:
                proceed.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertTrue(finished.is_set())
        self.assertFalse(home.exists())
        slot, path, lease = store.allocate_slot()
        try:
            (path / "agy").mkdir()
            (path / "workspace").mkdir()
            new = replace(record, slot_id=slot)
            store.save(new)
        finally:
            lease.release()
        self.assertEqual(store.get(KEY), new)

    async def test_path_validation_and_auth_directory_failure(self):
        for invalid in (None, ".", "..", "a..b", "../sid", "C:drive", "a/b", "a\\b", "a" * 129):
            self.assertFalse(is_safe_session_id(invalid))
            self.assertFalse(is_safe_slot_id(invalid))
            self.assertFalse(is_sha256_hex(invalid))
        self.assertTrue(is_safe_session_id("a.B-_1"))
        store = ResumeStore(self.root / "resume")
        slot, home, lease = store.allocate_slot()
        lease.release()
        self.assertIsNone(verify_persisted_home(store.root, slot))
        (home / "agy").mkdir()
        (home / "workspace").mkdir()
        self.assertEqual(verify_persisted_home(store.root, slot), home)
        (home / "agy" / AUTH_NAME).mkdir()
        with self.assertRaises(OSError):
            scrub_auth_file(home)
        store.delete_slot_dir("../resume")
        self.assertTrue(home.exists())
        file = home / "workspace" / "AGENTS.md"
        file.write_bytes(b"x" * (1024 * 1024 + 1))
        self.assertIsNone(file_sha256(file))
        if os.name == "posix":
            home.chmod(0o777)
            self.assertIsNone(verify_persisted_home(store.root, slot))

    async def test_links_never_followed(self):
        target = self.root / "outside"
        target.mkdir()
        sentinel = target / "keep"
        sentinel.touch()
        epoch = self.root / "auth-epoch-v1.json"
        try:
            epoch.symlink_to(sentinel)
        except OSError:
            if os.name == "nt":
                self.skipTest("当前 Windows 用户无创建符号链接的权限")
            raise
        current_epoch(self.root)
        self.assertFalse(epoch.is_symlink())
        self.assertEqual(sentinel.stat().st_size, 0)
        store = ResumeStore(self.root / "resume")
        store.root.symlink_to(target, target_is_directory=True)
        store.purge_all()
        slot, home, lease = store.allocate_slot()
        lease.release()
        (home / "agy").mkdir()
        (home / "workspace").symlink_to(target, target_is_directory=True)
        self.assertIsNone(verify_persisted_home(store.root, slot))
        auth = home / "agy" / AUTH_NAME
        auth.symlink_to(sentinel)
        scrub_auth_file(home)
        self.assertFalse(os.path.lexists(auth))
        self.assertIsNone(file_sha256(epoch.parent / "missing"))
        link = self.root / "AGENTS.md"
        link.symlink_to(sentinel)
        self.assertIsNone(file_sha256(link))
        store.index.symlink_to(sentinel)
        self.assertIsNone(store.get(KEY))
        self.assertFalse(store.index.is_symlink())
        store.prune_expired()
        self.assertFalse(home.exists())
        self.assertTrue(sentinel.exists())

    async def test_auth_replacement_scrubbed_only_after_exit_and_before_bridge(self):
        with patch("agy_provider.process.bridge_auth"):
            first = self.runtime(auth_bridge=True)
            session = await self.turn(first)
        home, client = session.home, session.client
        auth = home / "agy" / AUTH_NAME
        auth.touch()
        self.assertTrue(auth.is_file())
        self.assertIsNone(first.resume_store.get(KEY))

        def scrub(path):
            self.assertIsNotNone(client.proc.returncode)
            self.assertIsNone(first.resume_store.get(KEY))
            scrub_auth_file(path)

        with patch("agy_provider.sessions.scrub_auth_file", side_effect=scrub) as cleaned:
            await first.close()
            cleaned.assert_called_once_with(home)
        self.assertFalse(os.path.lexists(auth))
        auth.touch()

        def bridge(path):
            self.assertEqual(path, home)
            self.assertFalse(os.path.lexists(auth))
            self.assertIsNone(second.resume_store.get(KEY))
            auth.touch()

        second = self.runtime(auth_bridge=True)
        with patch("agy_provider.sessions.bridge_auth", side_effect=bridge) as linked:
            await self.turn(second, request(self.history))
            linked.assert_called_once_with(home)
        await second.close()
        self.assertFalse(os.path.lexists(auth))

    async def test_scrub_or_save_failure_destroys_home(self):
        for target in ("scrub", "save", "callback"):
            runtime = self.runtime()
            session = await self.turn(runtime)
            home = session.home
            (home / "agy" / AUTH_NAME).touch()
            failure = {
                "scrub": patch("agy_provider.sessions.scrub_auth_file", side_effect=PermissionError()),
                "save": patch.object(runtime.resume_store, "save", side_effect=ValueError()),
                "callback": patch("agy_provider.sessions.file_sha256", side_effect=RuntimeError()),
            }[target]
            with failure, patch.object(runtime.resume_store, "delete", side_effect=PermissionError()):
                await runtime.close()
            self.assertFalse(runtime._active_resume_slots)
            self.assertFalse(home.exists())
            self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_resume_errors_and_tier_disagreement(self):
        for mode in ("error", "unsupported", "tier_change", "auth_error", "policy_error"):
            with self.subTest(mode=mode):
                home = await self.suspend()
                count = len(self.events("new"))
                runtime = self.runtime()
                with patch.dict(os.environ, FAKE_CLI_RESUME_MODE=mode):
                    if mode.endswith("_error"):
                        with self.assertRaises(AgyError) as raised:
                            await self.turn(runtime, request(self.history))
                        self.assertEqual(raised.exception.code, mode.split("_")[0].upper())
                        self.assertEqual(raised.exception.rpc_stage, "session/resume")
                        self.assertEqual(len(self.events("new")), count)
                    else:
                        fresh = await self.turn(runtime, request(self.history))
                        self.assertEqual(fresh.turn_counter, 1)
                        self.assertEqual(len(self.events("new")), count + 1)
                self.assertFalse(home.exists())
                self.assertIsNone(runtime.resume_store.get(KEY))
                await runtime.close()

    async def test_new_epoch_and_environment_invalidate_binding(self):
        for change in ("provider", "identity", "epoch", "binary", "version", "policy", "agents", "ttl"):
            with self.subTest(change=change):
                home = await self.suspend()
                options, args = {}, {}
                info = INFO
                if change == "provider":
                    args["provider_id"] = "其他提供商"
                if change == "identity":
                    options["identity"] = "other"
                if change == "epoch":
                    rotate_epoch(self.root)
                if change == "binary":
                    info = replace(INFO, identity=(*IDENTITY[:-1], 99))
                if change == "version":
                    info = replace(INFO, version="1.6.2")
                if change == "policy":
                    options["enable_images"] = True
                if change == "agents":
                    (home / "workspace" / "AGENTS.md").write_text("变更", encoding="utf-8")
                runtime = self.runtime(**options)
                if change == "ttl":
                    self.assertGreater(runtime.resume_store.prune_expired(
                        now=time.time() + RESUME_TTL_SECONDS), 0)
                with (patch("agy_provider.sessions.discover", return_value=info),
                      patch("agy_provider.sessions.configured_binary_identity", return_value=info.identity)):
                    await self.turn(runtime, request(self.history), **args)
                self.assertFalse(home.exists())
                await runtime.close()
        self.assertFalse(self.events("resume"))

    async def test_full_history_and_context_mismatches_remove_slot(self):
        history = [*self.history, message("user", "第二轮"), message("assistant", "reply:1")]
        middle = history.copy()
        middle[1] = message("assistant", "编辑后的内容")
        gap = history + [message("user", "分叉"), message("assistant", "追加答复")]
        cases = (
            ("中间编辑", request(middle), {}),
            ("清空", request(), {}),
            ("裁剪", request(history[-2:]), {}),
            ("分叉", request(history[:2]), {}),
            ("历史缺口", request(gap), {}),
            ("人格", request(history, system="其他人格"), {}),
            ("模型", request(history), {"model": "opaque-id"}),
            ("档位", request(history), {"effort": "low"}),
            ("工具", request(history), {"tools": snapshot()}),
            ("内置权限", request(history), {"allow_builtins": True}),
        )
        for kind, req, args in cases:
            with self.subTest(kind=kind):
                home = await self.suspend(req=request(self.history, "第二轮"))
                runtime = self.runtime()
                result = await runtime.try_resume(
                    Session(), KEY, "合成提供商", req, args.get("model", "gemini-test"),
                    args.get("effort", "high"), args.get("tools"),
                    allow_builtins=args.get("allow_builtins", False), tombstone=None, select_fn=select,
                )
                self.assertIsNone(result)
                self.assertFalse(home.exists())
                self.assertIsNone(runtime.resume_store.get(KEY))
                await runtime.close()
        self.assertFalse(self.events("resume"))

    async def test_historical_temporary_parts_and_images_are_compared(self):
        await self.suspend()
        runtime = self.runtime()
        record = runtime.resume_store.get(KEY)
        original = request(self.history)
        original.messages[0]["content"] = [
            {"type": "text", "text": "临时附注"},
            {"type": "historical_image", "image_sha256": digest("合成图片")},
        ]
        record = replace(record, host_expected=original.hashes[:-1])
        for idx, field in ((0, "text"), (1, "image_sha256")):
            changed = request(self.history)
            parts = [dict(item) for item in original.messages[0]["content"]]
            parts[idx][field] = digest("另一份内容")
            changed.messages[0]["content"] = parts
            decision = check_persisted_reuse(record, changed, "gemini-test", "high", None)
            self.assertFalse(decision.reuse)
            self.assertEqual(decision.history_relation, "rewrite")

    async def test_host_append_uses_only_gap_and_rebuilds_on_budget_overflow(self):
        for size in (1, 600):
            home = await self.suspend()
            runtime = self.runtime(history_bytes=4096)
            history = [*self.history, message("assistant", "/" * size)]
            session = await self.turn(runtime, request(history, "x" * 1000))
            trace = runtime.telemetry.history[-1]
            self.assertEqual(trace["reused"], size == 1)
            self.assertEqual(trace["history_relation"], "host_append" if size == 1 else "append_gap")
            self.assertEqual(session.home == home, size == 1)
            self.assertEqual(home.exists(), size == 1)
            await runtime.close()

    async def test_auth_changed_rotates_epoch_and_clears_offline_and_pending(self):
        home = await self.suspend()
        runtime = self.runtime()
        active = await self.turn(runtime, key=digest("其他"))
        service = SimpleNamespace(root=self.root, settings=self.settings, auth_epoch=0, cached_models=[],
                                  efforts_by_model={}, quota=Mock())
        epoch = current_epoch(self.root)
        old_runtime = SimpleNamespace(invalidate_model_cache=Mock())
        with patch("agy_provider.onboarding.active_instances", return_value=[
            SimpleNamespace(runtime=runtime), SimpleNamespace(runtime=old_runtime),
        ]):
            Onboarding._auth_changed(service)
        await runtime.initialize_resume()
        self.assertNotEqual(epoch, current_epoch(self.root))
        self.assertFalse(active.resume_clean)
        self.assertIsNone(active.resume_pending_record)
        self.assertFalse(active.persist_on_close)
        self.assertFalse(runtime.model_cache)
        self.assertFalse(home.exists())
        old_runtime.invalidate_model_cache.assert_called_once()
        await runtime.close()
        self.assertFalse(runtime.resume_root.exists())

    async def test_admin_rebuild_and_tombstones(self):
        runtime = self.runtime()
        session = await self.turn(runtime)
        home = session.home
        handle = session_snapshot(runtime, "instance", "scope")[0]["session_handle"]
        service = SimpleNamespace(context=SimpleNamespace(provider_manager=None), closed=False, csrf="scope")
        with patch("agy_provider.session_admin.session_admin_instance",
                   return_value=SimpleNamespace(runtime=runtime)):
            await rebuild_session(service, "instance", handle)
        self.assertFalse(home.exists())
        self.assertIsNone(runtime.resume_store.get(KEY))
        for reason in ("manual_rebuild", "previous_error", "abort", "process_dead",
                       "upstream_compaction_detected"):
            self.assertFalse(runtime.can_try_resume(KEY, reason))
        self.assertIsNone(runtime.telemetry.peek_tombstone("other"))
        self.assertEqual(runtime.telemetry.peek_tombstone(KEY), "manual_rebuild")

    async def test_unclean_tool_states_do_not_checkpoint(self):
        runtime = self.runtime()
        session = await self.turn(runtime, tools=snapshot())
        for owner, field, value in (
            (session, "retire_on_release", True), (session, "timed_out_tool", object()),
            (session, "finalization_signal", asyncio.Event()), (session.broker, "delivery_uncertain", True),
            (session.broker, "ledger_near_limit", lambda: True),
            (session, "host_expected", [digest("过长")] * (MAX_HOST_EXPECTED_HASHES + 1)),
            (session.client, "session_id", "../bad"),
        ):
            with self.subTest(field=field), patch.object(owner, field, value):
                runtime.checkpoint_resumable(session, KEY, "合成提供商")
                self.assertFalse(session.resume_clean)
                self.assertIsNone(session.resume_pending_record)
        await runtime.close()
        self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_tool_handoff_abandonment_or_timeout_and_compaction_are_dirty(self):
        for timeout in (False, True):
            runtime = self.runtime()
            await self.turn(runtime, tools=snapshot())
            signal = asyncio.Event()
            call = PendingCall("call", "lookup", {}, asyncio.get_running_loop().create_future())

            async def events(client, prompt, broker):
                yield Event("tools", result={"call": call, "broker": broker, "client": client})

            with patch("agy_provider.sessions.tool_events", events):
                stream = runtime.stream(request(self.history), KEY, "gemini-test", "high", snapshot(),
                                        host_signal=signal)
                self.assertEqual((await anext(stream)).kind, "tools")
                self.assertFalse(runtime.sessions[KEY].resume_clean)
                call.execution_timed_out = timeout
                await stream.aclose()
            if timeout:
                self.assertIsNotNone(runtime.sessions[KEY].timed_out_tool)
            await runtime.close()
            self.assertIsNone(runtime.resume_store.get(KEY))
            self.assertFalse(list(runtime.resume_root.glob("slot-*")))
        runtime = self.runtime()
        scenario = self.root / "scenario"
        scenario.write_text("context-drop", encoding="utf-8")
        with patch.dict(os.environ, AGY_SCENARIO_FILE=str(scenario)):
            await self.turn(runtime)
        self.assertEqual(runtime.telemetry.peek_tombstone(KEY), "upstream_compaction_detected")
        self.assertIsNone(runtime.resume_store.get(KEY))
        self.assertFalse(list(runtime.resume_root.glob("slot-*")))

    async def test_cancel_during_resume_consumes_once_and_cleans_process(self):
        home = await self.suspend()
        runtime = self.runtime()
        entered = asyncio.Event()

        async def pause(*args):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(AcpClient, "resume_session", pause):
            pending = asyncio.create_task(self.turn(runtime, request(self.history)))
            await asyncio.wait_for(entered.wait(), 10)
            self.assertIsNone(runtime.resume_store.get(KEY))
            self.assertIn(home.name, runtime._active_resume_slots)
            self.assertEqual(runtime.resume_store.prune_expired(active_slots=runtime._active_resume_slots), 0)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertFalse(runtime._active_resume_slots)
        self.assertFalse(home.exists())
        self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_crash_does_not_publish_and_restart_reaps_orphans(self):
        home = await self.suspend()
        runtime = self.runtime()
        restored = await self.turn(runtime, request(self.history))
        self.assertEqual(restored.home, home)
        self.assertIsNone(runtime.resume_store.get(KEY))
        overlapping = self.runtime()
        self.assertTrue(home.exists())
        await overlapping.close()
        restored.client.proc.kill()
        await restored.client.proc.wait()
        await runtime.close()
        self.assertIsNone(runtime.resume_store.get(KEY))
        self.assertFalse(home.exists())
        # 宿主强制退出时可能留下未登记的目录，重启只能清理。
        _, orphan, lease = runtime.resume_store.allocate_slot()
        lease.release()
        (orphan / "agy").mkdir()
        (orphan / "agy" / AUTH_NAME).touch()
        (orphan / "workspace").mkdir()
        restarted = self.runtime()
        await restarted.initialize_resume()
        self.assertFalse(orphan.exists())
        await self.turn(restarted, request(self.history))
        self.assertEqual(len(self.events("resume")), 1)
        self.assertEqual(len(self.events("new")), 2)

    async def test_login_change_during_resume_aborts_before_prompt(self):
        home = await self.suspend()
        runtime = self.runtime()
        original = AcpClient.resume_session

        async def switched(client, *args):
            result = await original(client, *args)
            rotate_epoch(self.root)
            runtime.invalidate_auth()
            return result

        with patch.object(AcpClient, "resume_session", switched), self.assertRaises(AgyError) as caught:
            await self.turn(runtime, request(self.history))
        self.assertEqual(caught.exception.code, "AUTH")
        self.assertFalse(home.exists())
        self.assertEqual(len(self.events("prompt")), 1)
        self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_cli_replaced_during_resume_propagates(self):
        home = await self.suspend()
        runtime = self.runtime()
        self.binary.side_effect = [IDENTITY, IDENTITY, None]
        with self.assertRaises(AgyError) as raised:
            await self.turn(runtime, request(self.history))
        self.assertEqual(raised.exception.code, "CLI_CHANGED")
        self.assertFalse(home.exists())
        self.assertEqual(len(self.events("new")), 1)

    async def test_post_resume_delivery_failure_remains_non_replayable(self):
        with patch.dict(sys.modules, _load_provider_module(self.root)):
            sys.modules.pop("agy_provider.provider", None)
            module = importlib.import_module("agy_provider.provider")
            self.addCleanup(module.configure, Settings())
            module.configure(self.settings)
            config = {"id": "provider", "model": "gemini-test", "agy_history_id": "a" * 32}
            for kind in ("text", "tools"):
                first = module.AgyProvider(config, {})
                self.addAsyncCleanup(first.terminate)
                await first.text_chat(prompt="合成输入", session_id="宿主会话")
                await first.terminate()
                second = module.AgyProvider(config, {})
                self.addAsyncCleanup(second.terminate)

                async def fail(client, prompt, broker):
                    if kind == "text":
                        yield Event("text", "合成输出")
                    else:
                        call = PendingCall("call", "lookup", {}, asyncio.get_running_loop().create_future())
                        yield Event("tools", result={"call": call})
                    raise AgyError("UPSTREAM", "合成错误")

                with patch("agy_provider.sessions.tool_events", fail), self.assertRaises(AgyError) as caught:
                    await second.text_chat(prompt="追问", session_id="宿主会话", contexts=self.history)
                self.assertTrue(caught.exception.no_retry)
                self.assertTrue(caught.exception.no_fallback)
                await second.terminate()
                self.assertFalse(list(second.runtime.resume_root.glob("slot-*")))
        self.assertEqual(len(self.events("resume")), 2)

    async def test_interrupted_done_never_publishes_checkpoint(self):
        for error in (None, asyncio.CancelledError(), RuntimeError()):
            with self.subTest(error=error):
                runtime = self.runtime()
                source = runtime.stream(request(), KEY, "gemini-test", "high")
                async for event in source:
                    if event.kind == "done":
                        break
                self.assertEqual(event.kind, "done")
                session = runtime.sessions[KEY]
                home = session.home
                self.assertFalse(session.resume_clean)
                if error is None:
                    await source.aclose()
                else:
                    with self.assertRaises(type(error)):
                        await source.athrow(error)
                self.assertIsNone(session.resume_pending_record)
                self.assertFalse(session.resume_clean or session.persist_on_close)
                await runtime.close()
                self.assertFalse(home.exists())
                self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_cancel_during_lease_release_revokes_checkpoint(self):
        for saved in (False, True):
            with self.subTest(saved=saved):
                runtime = self.runtime()
                release = runtime._release
                entered, proceed = asyncio.Event(), asyncio.Event()
                captured = []

                async def delayed(key, session, temporary):
                    self.assertTrue(session.resume_clean)
                    captured.append((session, session.home))
                    if saved:
                        runtime.stopped = True
                        await release(key, session, temporary)
                    entered.set()
                    await proceed.wait()
                    if not saved:
                        await release(key, session, temporary)

                with patch.object(runtime, "_release", delayed):
                    task = asyncio.create_task(self.turn(runtime))
                    try:
                        await asyncio.wait_for(entered.wait(), 5)
                        session, home = captured[0]
                        if saved:
                            self.assertIsNotNone(runtime.resume_store.get(KEY))
                        task.cancel()
                        await asyncio.sleep(0)
                        self.assertFalse(task.done())
                        self.assertFalse(session.resume_clean)
                        self.assertIsNone(session.resume_pending_record)
                    finally:
                        proceed.set()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                if not saved:
                    await runtime._retire(KEY, session, "idle_expired")
                await runtime.close()
                self.assertFalse(home.exists())
                self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_source_failure_after_done_and_busy_shutdown(self):
        async def failed_source(*args):
            yield Event("text", "合成输出")
            yield Event("done", result={"stopReason": "end_turn"})
            raise RuntimeError()

        runtime = self.runtime()
        with patch("agy_provider.sessions.tool_events", failed_source), self.assertRaises(RuntimeError):
            await self.turn(runtime)
        self.assertFalse(runtime.sessions[KEY].resume_clean)
        await runtime.close()
        for reason in ("pool_evicted", "idle_expired", None):
            runtime = self.runtime()
            session = await self.turn(runtime)
            home = session.home
            session.busy = True
            if reason is None:
                await runtime.close()
            else:
                await runtime._retire(KEY, session, reason)
            self.assertFalse(home.exists())
            self.assertIsNone(runtime.resume_store.get(KEY))
            await runtime.close()

    async def test_index_failure_does_not_block_shutdown(self):
        runtime = self.runtime()
        first = await self.turn(runtime)
        second = await self.turn(runtime, key=digest("其他"))
        with patch.object(runtime.resume_store, "delete", side_effect=PermissionError()) as failing:
            for session in (first, second):
                (session.home / "agy" / AUTH_NAME).touch()
                session.retire_on_release = True
            homes = [first.home, second.home]
            clients = [first.client, second.client]
            closer = runtime._retire(KEY, first)
            self.assertFalse(first.resume_clean or first.persist_on_close)
            self.assertIsNone(first.resume_pending_record)
            await runtime.close()
            await closer
            self.assertGreaterEqual(failing.call_count, 2)
        self.assertTrue(all(not client.alive for client in clients))
        self.assertTrue(all(not home.exists() for home in homes))
        self.assertFalse(runtime._active_resume_slots)

    async def test_discard_persisted_failures_block_prompt_and_prevent_stale_resume(self):
        """已有活跃会话在发包前撤销旧检查点失败（锁超时/只读/满盘/替换/删目录/槽位占用）时，必须阻断发包。"""
        import errno

        failure_cases = (
            ("timeout", TimeoutError("index lock busy")),
            ("permission", PermissionError("read-only index")),
            ("enospc", OSError(errno.ENOSPC, "no space left")),
            ("erofs", OSError(errno.EROFS, "read-only filesystem")),
            ("replace_error", OSError("atomic replace failed")),
            ("dir_remove_error", PermissionError("slot dir locked")),
            ("slot_lease_busy", None),
        )
        for label, exc in failure_cases:
            with self.subTest(case=label):
                # 1. 先让活跃运行时完成第 1 轮（持有在线会话），再在磁盘索引中存在对应旧检查点。
                active = self.runtime()
                self.addAsyncCleanup(active.close)
                await self.turn(active)
                stale_rt = self.runtime()
                self.addAsyncCleanup(stale_rt.close)
                stale_session = await self.turn(stale_rt)
                stale_slot = stale_session.persisted_slot_id
                await stale_rt.close()
                saved = active.resume_store.get(KEY)
                self.assertIsNotNone(saved)
                self.assertEqual(saved.slot_id, stale_slot)

                # 2. 活跃会话准备发送第 2 轮 prompt 时，在撤销旧检查点阶段注入故障。
                before_prompts = len(self.events("prompt"))
                held_lease = None
                if label == "slot_lease_busy":
                    held_lease = SlotLease.try_acquire(active.resume_root, stale_slot)
                    self.assertIsNotNone(held_lease)
                    cm = patch("agy_provider.session_resume._LOCK_TIMEOUT_SECONDS", 1.0)
                elif label == "replace_error":
                    cm = patch("agy_provider.session_resume.os.replace", side_effect=exc)
                elif label == "timeout":
                    cm = patch("agy_provider.session_resume._acquire_file", side_effect=exc)
                elif label == "dir_remove_error":
                    cm = patch("agy_provider.session_resume._remove", side_effect=exc)
                else:
                    cm = patch.object(active.resume_store, "_commit", side_effect=exc)
                try:
                    with cm, self.assertRaises(AgyError) as caught:
                        await self.turn(active, request(self.history, "second"))
                finally:
                    if held_lease is not None:
                        held_lease.release()
                self.assertEqual(caught.exception.code, "CLOSED")
                self.assertTrue(caught.exception.no_retry)
                self.assertEqual(len(self.events("prompt")), before_prompts)
                self.assertNotIn(KEY, active.sessions)
                await active.close()
                active.resume_store.purge_all()

    async def test_delayed_old_runtime_save_rejected_by_revocation_watermark(self):
        """新运行时发包前写下撤销水位后，旧运行时延迟保存的旧检查点必须被拒绝并销毁，不能在重启后复活。"""
        old_rt = self.runtime()
        self.addAsyncCleanup(old_rt.close)
        old_session = await self.turn(old_rt)
        old_record = old_session.resume_pending_record
        old_home = old_session.home
        self.assertIsNotNone(old_record)
        self.assertTrue(old_home.is_dir())

        # 新运行时在旧运行时尚未落盘保存时发起新轮次并成功发包（写入撤销水位）。
        new_rt = self.runtime()
        self.addAsyncCleanup(new_rt.close)
        await self.turn(new_rt, request([message("user", "new-branch")], "after-old"))
        # 模拟新运行时发包后异常退出（未保存新检查点），仅旧运行时随后延迟完成正常关闭保存。
        await old_rt.close()
        self.assertFalse(old_home.exists())
        self.assertIsNone(old_rt.resume_store.get(KEY))
        await new_rt.close()

    async def test_resume_replaces_settings_before_cli_start(self):
        for missing in (True, False):
            home = await self.suspend()
            settings = home / "agy" / "settings.json"
            if missing:
                settings.unlink()
            else:
                settings.write_text('{"toolPermission":"unsafe"}', encoding="utf-8")
            start = AcpClient.start

            async def checked(client, argv, cwd):
                self.assertEqual(cwd, home / "workspace")
                self.assertEqual(json.loads(settings.read_text(encoding="utf-8")),
                                 {"toolPermission": "strict", "agentMode": ""})
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
                await start(client, argv, cwd)

            runtime = self.runtime()
            with patch.object(AcpClient, "start", checked):
                restored = await self.turn(runtime, request(self.history))
            self.assertEqual(restored.home, home)
            await runtime.close()

    async def test_settings_symlink_and_guardrails_change_reject_resume(self):
        home = await self.suspend()
        runtime = self.runtime()
        with patch("agy_provider.sessions._guardrails", return_value="已更新的护栏"):
            cold = await self.turn(runtime, request(self.history))
        self.assertNotEqual(cold.home, home)
        self.assertFalse(home.exists())
        await runtime.close()
        home = await self.suspend()
        target = self.root / "outside.json"
        target.write_text("保持原样", encoding="utf-8")
        settings = home / "agy" / "settings.json"
        settings.unlink()
        try:
            settings.symlink_to(target)
        except OSError:
            if os.name == "nt":
                self.skipTest("当前 Windows 用户无创建符号链接的权限")
            raise
        with self.assertRaises((OSError, ValueError)):
            ensure_strict_settings(home)
        cold = await self.turn(self.runtime(), request(self.history))
        self.assertNotEqual(cold.home, home)
        self.assertFalse(home.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "保持原样")
        self.assertFalse(self.events("resume"))

    async def test_windows_read_checks_open_handle_before_reading(self):
        path = self.root / "AGENTS.md"
        path.write_bytes(b"abc")
        original = os.path.samestat

        def mismatch(left, right):
            return stat.S_ISDIR(left.st_mode) and original(left, right)

        with patch.object(session_resume, "_DIR_FD", False):
            self.assertIsNotNone(file_sha256(path))
            with patch("os.path.samestat", side_effect=mismatch):
                self.assertIsNone(file_sha256(path))
            for changes in ({"st_size": 1025}, {"st_nlink": 2}, {"st_mode": stat.S_IFDIR}):
                info = SimpleNamespace(**dict({"st_size": 3, "st_nlink": 1, "st_mode": stat.S_IFREG},
                                             **changes))
                with patch("os.fstat", return_value=info), self.assertRaises(ValueError):
                    session_resume._bounded_read(path, 1024)

    @unittest.skipUnless(session_resume._DIR_FD, "需要 POSIX 目录描述符和无跟随标志")
    async def test_posix_operations_stay_on_open_directory(self):
        home = await self.suspend()
        app = home / "agy"
        moved = home / "original"
        outside = self.root / "outside"
        outside.mkdir()
        (app / AUTH_NAME).touch()
        (outside / AUTH_NAME).touch()
        unlink = os.unlink

        def swap(name, *, dir_fd=None):
            self.assertEqual(name, AUTH_NAME)
            self.assertIsNotNone(dir_fd)
            app.rename(moved)
            app.symlink_to(outside, target_is_directory=True)
            unlink(name, dir_fd=dir_fd)

        with patch("os.unlink", side_effect=swap):
            scrub_auth_file(home)
        self.assertTrue((outside / AUTH_NAME).exists())
        self.assertFalse((moved / AUTH_NAME).exists())
        self.assertIsNone(verify_persisted_home(home.parent, home.name))
        with self.assertRaises(OSError):
            ensure_strict_settings(home)
        self.assertFalse((outside / "settings.json").exists())
        app.unlink()
        moved.rename(app)
        with (patch("os.open", wraps=os.open) as opened,
              patch("os.replace", wraps=os.replace) as replaced):
            ensure_strict_settings(home)
            self.assertIsNotNone(file_sha256(home / "workspace" / "AGENTS.md"))
            self.assertEqual(verify_persisted_home(home.parent, home.name), home)
        self.assertTrue(all(call.args[1] & os.O_NOFOLLOW for call in opened.call_args_list))
        relative = replaced.call_args.kwargs
        self.assertIsNotNone(relative["src_dir_fd"])
        self.assertEqual(relative["src_dir_fd"], relative["dst_dir_fd"])

    async def test_two_processes_cannot_consume_or_delete_live_slots(self):
        home = await self.suspend()
        common = """
import sys
from pathlib import Path
from agy_provider.session_resume import ResumeStore, SlotLease
root, slot, key = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
store = ResumeStore(root, max_slots=1)
"""
        holder = common + """
lease = SlotLease.try_acquire(root, slot)
assert lease is not None
assert SlotLease.try_acquire(root, slot) is None
orphan, path, active = store.allocate_slot()
try:
    print(orphan, flush=True)
    sys.stdin.readline()
finally:
    active.release()
    lease.release()
"""
        contender = common + """
from dataclasses import replace
import json
from agy_provider.session_resume import PersistedSessionRecord
orphan = sys.argv[4]
assert SlotLease.try_acquire(root, slot) is None
assert store.get(key) is None
assert store.consume(key) is None
assert not store.delete(key)
record = PersistedSessionRecord.from_dict(json.loads(store.index.read_bytes())["records"][key])
new, path, lease = store.allocate_slot()
try:
    try:
        store.save(replace(record, slot_id=new, session_key="b" * 64))
    except ValueError:
        pass
    else:
        raise AssertionError("旧槽位不可淘汰时不应允许突破 max_slots 提交。")
    assert list(json.loads(store.index.read_bytes())["records"]) == [key]
    assert store.prune_expired(now=record.expires_at + 1) == 0
    store.purge_all()
    assert all((root / item).is_dir() for item in (slot, orphan, new))
finally:
    lease.release()
"""
        async def child(script, *extra):
            return await asyncio.create_subprocess_exec(
                sys.executable, "-S", "-c", script, str(home.parent), home.name, KEY, *extra,
                cwd=Path(__file__).resolve().parents[1], stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )

        first = await child(holder)
        try:
            orphan = (await asyncio.wait_for(first.stdout.readline(), 15)).decode().strip()
            self.assertTrue(is_safe_slot_id(orphan))
            second = await child(contender, orphan)
            try:
                _, errors = await asyncio.wait_for(second.communicate(), 20)
                self.assertEqual(second.returncode, 0, errors.decode(errors="replace"))
            finally:
                if second.returncode is None:
                    second.kill()
                    await second.wait()
            self.assertIsNone(first.returncode)
            self.assertTrue(home.exists())
        finally:
            first.stdin.close()
            await asyncio.wait_for(first.wait(), 15)
        self.assertEqual(first.returncode, 0)
        store = ResumeStore(home.parent)
        lease = SlotLease.try_acquire(home.parent, home.name)
        self.assertIsNotNone(lease)
        try:
            self.assertIsNone(await asyncio.to_thread(SlotLease.try_acquire, home.parent, home.name))
        finally:
            lease.release()
        stale = home.parent / (".slot-" + "c" * 32 + ".lock")
        stale.touch()
        self.assertEqual(store.prune_expired(), 3)
        self.assertFalse(stale.exists())
        self.assertFalse(list(home.parent.glob(".slot-*.lock")))

    async def test_close_timeout_discards_clean_home(self):
        runtime = self.runtime()
        session = await self.turn(runtime, tools=snapshot())
        client, home = session.client, session.home

        async def blocked(*args):
            await asyncio.Event().wait()

        close = client.close_session

        async def timed_close():
            return await close(0.01)

        with (patch.object(client, "request", side_effect=blocked),
              patch.object(client, "close_session", side_effect=timed_close) as closing,
              patch.object(runtime.resume_store, "save") as save):
            await runtime.close()
            closing.assert_awaited_once()
            save.assert_not_called()
        self.assertIsNone(session.broker)
        self.assertFalse(client.alive)
        self.assertFalse(home.exists())
        self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_asymmetric_tier_is_never_resumed(self):
        for missing_record in (True, False):
            home = await self.suspend()
            runtime = self.runtime()
            store = runtime.resume_store
            record = store.get(KEY)
            if missing_record:
                store.save(replace(record, tier_id=None))
            with patch("agy_provider.transport._extract_tier_id",
                       return_value="initial" if missing_record else None):
                fresh = await self.turn(runtime, request(self.history))
            self.assertEqual(fresh.turn_counter, 1)
            self.assertNotEqual(fresh.home, home)
            self.assertFalse(home.exists())
            await runtime.close()
        self.assertEqual(len(self.events("resume")), 2)

    async def test_resume_rethrows_region_and_replay_barriers(self):
        for error in (AgyError("REGION", "地区受限"),
                      AgyError("UPSTREAM", "禁止重试", no_retry=True),
                      AgyError("PROTOCOL", "禁止回退", no_fallback=True)):
            home = await self.suspend()
            runtime = self.runtime()
            with (patch.object(AcpClient, "resume_session", side_effect=error),
                  patch.object(runtime, "open") as cold, self.assertRaises(AgyError) as caught):
                await self.turn(runtime, request(self.history))
            self.assertIs(caught.exception, error)
            cold.assert_not_called()
            self.assertFalse(home.exists())
            self.assertFalse(runtime._active_resume_slots)
            await runtime.close()

    async def test_cleanup_failure_preserves_original_replay_barriers(self):
        for resume in (True, False):
            with self.subTest(resume=resume):
                if resume:
                    await self.suspend()
                runtime = self.runtime()
                original = Session.close_unlocked
                error = AgyError("REGION", "地区受限", no_retry=True, no_fallback=True)

                async def failed_cleanup(session):
                    had_client = session.client is not None
                    await original(session)
                    if had_client:
                        raise PermissionError()

                method = "resume_session" if resume else "new_session"
                with (patch.object(AcpClient, method, side_effect=error),
                      patch.object(Session, "close_unlocked", failed_cleanup),
                      patch("agy_provider.sessions.logger") as logger,
                      self.assertRaises(AgyError) as caught):
                    await self.turn(runtime, request(self.history) if resume else request())
                self.assertIs(caught.exception, error)
                self.assertEqual(caught.exception.code, "REGION")
                self.assertTrue(caught.exception.no_retry and caught.exception.no_fallback)
                logger.warning.assert_called_once()
                await runtime.close()

    async def test_auth_revocation_between_resume_and_prompt(self):
        for change in ("invalidate", "generation", "retire", "client", "stop"):
            with self.subTest(change=change):
                home = await self.suspend()
                runtime = self.runtime()
                dirty = runtime.mark_resume_dirty
                count = len(self.events("prompt"))

                def changed(session, key):
                    dirty(session, key)
                    if change == "invalidate":
                        runtime.invalidate_auth()
                    elif change == "generation":
                        runtime.auth_generation += 1
                    elif change == "retire":
                        session.retire_on_release = True
                    elif change == "client":
                        session.client.reusable = False
                    else:
                        runtime.stopped = True

                with (patch.object(runtime, "mark_resume_dirty", changed),
                      patch.object(runtime, "discard_persisted", wraps=runtime.discard_persisted) as discard,
                      self.assertRaises(AgyError) as caught):
                    await self.turn(runtime, request(self.history))
                self.assertTrue(all(call.kwargs.get("slot_id") for call in discard.await_args_list))
                self.assertEqual(
                    caught.exception.code,
                    "AUTH" if change in ("invalidate", "generation") else "CLOSED",
                )
                if change != "stop":
                    self.assertTrue(caught.exception.no_retry)
                self.assertEqual(len(self.events("prompt")), count)
                self.assertFalse(home.exists())
                await runtime.close()

    async def test_auth_revocation_while_prompt_waits_for_write_lock(self):
        for change in ("invalidate", "generation", "retire", "client", "stop"):
            with self.subTest(change=change):
                runtime = self.runtime()
                waiting = asyncio.Event()
                write = AcpClient._write

                async def blocked(client, obj, **kwargs):
                    if obj.get("method") == "session/prompt":
                        await client.write_lock.acquire()
                        waiting.set()
                    await write(client, obj, **kwargs)

                with patch.object(AcpClient, "_write", blocked):
                    task = asyncio.create_task(self.turn(runtime))
                    await asyncio.wait_for(waiting.wait(), 5)
                    session = runtime.sessions[KEY]
                    client = session.client
                    stdin = client.proc.stdin
                    with patch.object(stdin, "write", wraps=stdin.write) as sent:
                        try:
                            self.assertIsNotNone(client.pre_prompt_guard)
                            if change == "invalidate":
                                runtime.invalidate_auth()
                            elif change == "generation":
                                runtime.auth_generation += 1
                            elif change == "retire":
                                session.retire_on_release = True
                            elif change == "client":
                                client.reusable = False
                            else:
                                runtime.stopped = True
                        finally:
                            client.write_lock.release()
                        with self.assertRaises(AgyError) as caught:
                            await task
                        self.assertFalse(any(b"session/prompt" in call.args[0] for call in sent.call_args_list))
                self.assertEqual(
                    caught.exception.code,
                    "AUTH" if change in ("invalidate", "generation") else "CLOSED",
                )
                if change != "stop":
                    self.assertTrue(caught.exception.no_retry)
                self.assertFalse(client.prompt_sent)
                self.assertIsNone(client.pre_prompt_guard)
                await runtime.close()

    async def test_auth_epoch_opt_in_and_failure_isolation(self):
        service = SimpleNamespace(root=self.root, settings=Settings(), auth_epoch=0,
                                  cached_models=[], efforts_by_model={}, quota=Mock())
        with patch("agy_provider.onboarding.active_instances", return_value=[]):
            Onboarding._auth_changed(service)
        self.assertFalse((self.root / "auth-epoch-v1.json").exists())
        self.assertFalse((self.root / ".auth-epoch.lock").exists())
        self.assertIsNone(getattr(service, "_auth_rotation_task", None))
        home = await self.suspend()
        runtime = self.runtime()
        session = await self.turn(runtime, key=digest("其他"))
        self.assertTrue(session.resume_clean)
        broken = Mock()
        broken.invalidate_auth.side_effect = RuntimeError()
        broken.disable_resume_for_process.side_effect = RuntimeError()
        legacy = SimpleNamespace(invalidate_model_cache=Mock())
        instances = [SimpleNamespace(runtime=item) for item in (broken, runtime, legacy)]
        with (patch("agy_provider.onboarding.active_instances", return_value=instances),
              patch("agy_provider.onboarding.rotate_epoch", side_effect=PermissionError()) as rotate,
              patch.object(runtime.resume_store, "purge_all", side_effect=PermissionError()),
              patch("agy_provider.onboarding.logger") as logger):
            Onboarding._auth_changed(service)
            self.assertFalse(runtime.resume_enabled)
            await runtime.initialize_resume()
            rotate.assert_called_once_with(self.root)
            logger.error.assert_called_once()
            self.assertTrue(logger.warning.called)
        broken.invalidate_auth.assert_called_once()
        legacy.invalidate_model_cache.assert_called_once()
        self.assertEqual(runtime.auth_generation, 1)
        self.assertTrue(runtime.resume_disabled_due_to_auth_error)
        self.assertFalse(runtime.resume_enabled or session.resume_clean)
        self.assertIsNone(session.resume_pending_record)
        await runtime.close()
        self.assertTrue(home.is_dir())
        self.assertIsNotNone(runtime.resume_store.get(KEY))
        fresh = self.runtime()
        self.assertFalse(fresh.resume_enabled)
        with patch.object(fresh.resume_store, "consume") as consume:
            cold = await self.turn(fresh, request(self.history))
            consume.assert_not_called()
        self.assertNotEqual(cold.home, home)
        self.assertFalse(cold.resume_clean)
        self.assertFalse(self.events("resume"))

    async def test_sync_epoch_failure_disables_before_invalidation(self):
        service = SimpleNamespace(root=self.root, settings=self.settings, auth_epoch=0,
                                  cached_models=[], efforts_by_model={}, quota=Mock())
        actions = []
        legacy = SimpleNamespace(
            disable_resume_for_process=lambda: actions.append("禁用"),
            invalidate_auth=lambda: actions.append("失效"),
        )
        with (patch("agy_provider.onboarding.active_instances", return_value=[SimpleNamespace(runtime=legacy)]),
              patch("agy_provider.onboarding.rotate_epoch", side_effect=TimeoutError()),
              patch("agy_provider.onboarding.logger") as logger):
            await asyncio.to_thread(Onboarding._auth_changed, service)
        logger.error.assert_called_once()
        self.assertEqual(actions, ["禁用", "失效"])
        self.assertFalse(self.runtime().resume_enabled)
        self.assertFalse(session_resume.is_epoch_rotation_pending(self.root))

    async def test_epoch_file_lock_timeout_does_not_block_loop(self):
        service = SimpleNamespace(root=self.root, settings=self.settings, auth_epoch=0,
                                  cached_models=[], efforts_by_model={}, quota=Mock())
        runtime = self.runtime()
        fd = session_resume._acquire_file(self.root / ".auth-epoch.lock", blocking=False)
        self.assertIsNotNone(fd)
        try:
            with (patch.object(session_resume, "_LOCK_TIMEOUT_SECONDS", 0.15),
                  patch("agy_provider.onboarding.active_instances",
                        return_value=[SimpleNamespace(runtime=runtime)]),
                  patch("agy_provider.onboarding.logger") as logger):
                start = time.monotonic()
                Onboarding._auth_changed(service)
                self.assertLess(time.monotonic() - start, 0.1)
                self.assertEqual(runtime.auth_generation, 1)
                self.assertTrue(session_resume.is_epoch_rotation_pending(self.root))
                fresh = self.runtime()
                self.assertFalse(fresh.resume_enabled)
                waiter = asyncio.create_task(fresh.initialize_resume())
                await asyncio.sleep(0.01)
                self.assertFalse(waiter.done())
                await asyncio.wait_for(asyncio.gather(waiter, runtime.initialize_resume()), 2)
                logger.error.assert_called_once()
                self.assertTrue(runtime.resume_disabled_due_to_auth_error)
                self.assertFalse(session_resume.is_epoch_rotation_pending(self.root))
                self.assertFalse(fresh.resume_enabled or self.runtime().resume_enabled)
                self.assertTrue(session_resume.is_resume_disabled_for_data_root(self.root))
        finally:
            session_resume._release_file(fd)

    async def test_lock_domains_and_rotation_counts(self):
        token = object()
        for item in (token, token, None):
            session_resume.begin_epoch_rotation(self.root, item)
        self.assertEqual(session_resume.pending_epoch_rotations(self.root), (token,))
        for _ in range(2):
            session_resume.finish_epoch_rotation(self.root, token)
        self.assertTrue(session_resume.is_epoch_rotation_pending(self.root))
        self.assertFalse(session_resume.pending_epoch_rotations(self.root))
        session_resume.finish_epoch_rotation(self.root)
        self.assertFalse(session_resume.is_epoch_rotation_pending(self.root))

        runtime = self.runtime()
        other = asyncio.new_event_loop()
        foreign = other.create_future()
        session_resume.begin_epoch_rotation(self.root, foreign)
        try:
            await asyncio.wait_for(runtime.initialize_resume(), 1)
            self.assertFalse(runtime.resume_enabled)
        finally:
            session_resume.finish_epoch_rotation(self.root, foreign)
            foreign.cancel()
            other.close()
        self.assertTrue(runtime.resume_enabled)

        store = ResumeStore(self.root / "resume")
        with patch.object(session_resume, "_LOCK_TIMEOUT_SECONDS", 0.05):
            with session_resume._EPOCH_LOCK:
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(asyncio.to_thread(current_epoch, self.root), 1)
                slot, _, lease = await asyncio.to_thread(store.allocate_slot)
            with session_resume._INDEX_LOCK:
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(asyncio.to_thread(store.get, KEY), 1)
                await asyncio.wait_for(asyncio.to_thread(lease.release), 1)
                await asyncio.wait_for(asyncio.to_thread(current_epoch, self.root), 1)
            fd = session_resume._acquire_file(store.root / ".index.lock", blocking=False)
            try:
                with self.assertRaisesRegex(TimeoutError, "获取跨进程文件锁超时"):
                    await asyncio.wait_for(asyncio.to_thread(store.get, KEY), 1)
                lease = SlotLease.try_acquire(store.root, slot)
                self.assertIsNotNone(lease)
                lease.release()
            finally:
                session_resume._release_file(fd)

    async def test_serial_rotations_and_legacy_invalidation(self):
        service = SimpleNamespace(root=self.root, settings=self.settings, auth_epoch=0,
                                  cached_models=[], efforts_by_model={}, quota=Mock())
        runtime = self.runtime()
        await runtime.initialize_resume()
        started, proceed = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        calls = []

        def rotate(root):
            calls.append("开始")
            loop.call_soon_threadsafe(started.set)
            if not proceed.wait(5):
                raise AssertionError("未收到继续轮换信号。")
            rotate_epoch(root)
            calls.append("结束")

        legacy = SimpleNamespace(invalidate_auth=lambda: calls.append("失效"))
        with (patch("agy_provider.onboarding.active_instances", return_value=[SimpleNamespace(runtime=legacy)]),
              patch("agy_provider.onboarding.rotate_epoch", rotate)):
            Onboarding._auth_changed(service)
            try:
                await asyncio.wait_for(started.wait(), 5)
                waiter = asyncio.create_task(runtime.initialize_resume())
                await asyncio.sleep(0)
                Onboarding._auth_changed(service)
                await asyncio.sleep(0)
                self.assertEqual(len(session_resume.pending_epoch_rotations(self.root)), 2)
                self.assertFalse(runtime.resume_enabled or waiter.done())
            finally:
                proceed.set()
                await waiter
            self.assertTrue(service._auth_rotation_task.done())
            self.assertTrue(runtime.resume_enabled)
            self.assertEqual(calls, ["失效", "开始", "失效", "结束", "开始", "结束"])

    async def test_index_bound_and_disk_transactions_off_event_loop(self):
        runtime = self.runtime()
        loop_thread = threading.get_ident()
        calls = []

        def tracked(name, method):
            def checked(*args, **kwargs):
                calls.append((name, threading.get_ident()))
                return method(*args, **kwargs)

            return checked

        for name in ("allocate_slot", "consume", "delete", "save", "purge_all", "prune_expired"):
            self.enterContext(patch.object(ResumeStore, name, tracked(name, getattr(ResumeStore, name))))
        self.enterContext(patch("agy_provider.sessions.current_epoch", tracked("epoch", current_epoch)))
        await self.turn(runtime)
        await runtime.close()
        second = self.runtime()
        restored = await self.turn(second, request(self.history))
        self.assertEqual(restored.turn_counter, 2)
        second.invalidate_auth()
        await second.close()
        self.assertTrue(all(thread != loop_thread for _, thread in calls))
        self.assertEqual({name for name, _ in calls},
                         {"allocate_slot", "consume", "delete", "save", "purge_all", "prune_expired", "epoch"})
        store = ResumeStore(self.root / "oversized")
        store.root.mkdir()
        with store.index.open("wb") as stream:
            stream.truncate(16 * 1024 * 1024 + 1)
        with patch("agy_provider.session_resume.json.loads", side_effect=AssertionError("超限索引进入解析")):
            self.assertIsNone(store.get(KEY))
        self.assertEqual(json.loads(store.index.read_bytes())["records"], {})

    async def test_strict_session_capabilities(self):
        original = AcpClient.request
        for resume, close, expected in ((False, None, False), (0, "", False), (1, [], False),
                                        (True, {}, True), ({}, True, True)):
            async def response(client, method, *args, **kwargs):
                result = await original(client, method, *args, **kwargs)
                result["agentCapabilities"]["sessionCapabilities"] = {"resume": resume, "close": close}
                return result

            client = AcpClient(self.settings)
            try:
                with patch.object(AcpClient, "request", response):
                    await client.start([sys.executable, str(FIXTURE), "echo"], self.root)
                self.assertIs(client.supports_resume, expected)
                self.assertIs(client.supports_close, expected)
            finally:
                await client.close()

    def test_english_resume_config(self):
        path = Path(__file__).resolve().parents[1] / ".astrbot-plugin" / "i18n" / "en-US.json"
        entry = json.loads(path.read_text(encoding="utf-8"))["config"]["experimental_session_resume"]
        text = (entry["description"] + " " + entry["hint"]).lower()
        self.assertNotRegex(text, "[一-鿿]")
        for phrase in ("experimental", "off by default", "single-user, single-account",
                       "metadata and hashes only", "isolated", "24 hours",
                       "invalidates", "agy login", "unsupported",
                       "reload", "remove saved traces"):
            self.assertIn(phrase, text)

    async def test_tool_queue_waits_for_done_delivery(self):
        for delivered in (False, True):
            runtime = self.runtime()
            source = chat_events(runtime, request(), KEY, "gemini-test", "high", snapshot(), asyncio.Event())
            async for event in source:
                if event.kind == "done":
                    break
            session = runtime.sessions[KEY]
            self.assertTrue(session.busy)
            self.assertFalse(session.resume_clean)
            if delivered:
                with self.assertRaises(StopAsyncIteration):
                    await anext(source)
            else:
                await source.aclose()
            self.assertEqual(session.resume_clean, delivered)
            await runtime.close()
            self.assertEqual(runtime.resume_store.get(KEY) is not None, delivered)

    def stream_provider(self, **settings):
        self.enterContext(patch.dict(sys.modules, _load_provider_module(self.root)))
        sys.modules.pop("agy_provider.provider", None)
        module = importlib.import_module("agy_provider.provider")
        self.addCleanup(module.configure, Settings())
        module.configure(replace(self.settings, **settings))
        provider = module.AgyProvider(
            {"id": "provider", "model": "gemini-test", "agy_history_id": "a" * 32}, {},
        )
        self.addAsyncCleanup(provider.terminate)
        return provider

    async def runner_step(self, provider, **kwargs):
        # AstrBot 4.30 的每一步在首个非 chunk 帧处退出，不再请求下一帧。
        async with asyncio.timeout(10), aclosing(provider.text_chat_stream(
            session_id="宿主会话", conversation_id="对话编号", **kwargs,
        )) as stream:
            async for response in stream:
                if not response.is_chunk:
                    break
            else:
                self.fail("缺少最终帧")
        return response

    async def test_stream_final_close_checkpoints_and_resumes(self):
        provider = self.stream_provider()
        runtime = provider.runtime
        with patch.object(runtime, "checkpoint_resumable", wraps=runtime.checkpoint_resumable) as checkpoint:
            final = await self.runner_step(provider, prompt="合成输入", abort_signal=asyncio.Event())
            self.assertEqual(final.completion_text, "reply:1")
            checkpoint.assert_called_once_with(runtime.sessions[KEY], KEY, provider.provider_id)
        self.assertFalse(runtime.active_leases or runtime.entry_locks)
        self.assertTrue(runtime.sessions[KEY].resume_clean)
        await provider.terminate()
        self.assertIsNotNone(runtime.resume_store.get(KEY))

        restarted = type(provider)(provider.provider_config, {})
        self.addAsyncCleanup(restarted.terminate)
        await self.runner_step(restarted, contexts=self.history, prompt="追问", abort_signal=asyncio.Event())
        self.assertEqual(len(self.events("resume")), 1)
        self.assertEqual(len(self.events("new")), 1)
        self.assertTrue(restarted.runtime.telemetry.history[-1]["reused"])
        self.assertFalse(self.events("prompt")[-1]["replay"])

    async def test_stream_tool_handoff_checkpoints_only_after_final_close(self):
        # 工具夹具模拟 100k -> 20k 用量下降，本例不触发上游压缩退役。
        provider = self.stream_provider(context_compaction_min_peak=200000)
        runtime = provider.runtime
        self.enterContext(patch("agy_provider.sessions.launch_args", return_value=[
            sys.executable, str(FIXTURE.with_name("fake_tool_cli.py")), "--lazy-no-args", "lookup",
        ]))
        kwargs = dict(abort_signal=asyncio.Event(), func_tool=SimpleNamespace(tools=[_tool("lookup")]))
        history = [message("user", "合成输入")]
        with patch.object(runtime, "checkpoint_resumable", wraps=runtime.checkpoint_resumable) as checkpoint:
            handoff = await self.runner_step(provider, contexts=history, **kwargs)
            self.assertEqual(handoff.tools_call_name, ["lookup"])
            checkpoint.assert_not_called()
            turn = runtime.turns[KEY]
            self.assertFalse(turn.done_delivered.is_set())
            call_id = handoff.tools_call_ids[0]
            history.extend([
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": call_id, "function": {"name": "lookup", "arguments": {}},
                }]},
                {"role": "tool", "tool_call_id": call_id, "content": "合成结果"},
            ])
            final = await self.runner_step(provider, contexts=history, **kwargs)
            self.assertEqual(final.completion_text, "合成结果")
            self.assertTrue(turn.done_delivered.is_set())
            checkpoint.assert_called_once_with(runtime.sessions[KEY], KEY, provider.provider_id)
        self.assertTrue(turn.task.done() and turn.watcher.done())
        self.assertFalse(runtime.turns or runtime.active_leases or runtime.entry_locks)
        await provider.terminate()
        self.assertIsNotNone(runtime.resume_store.get(KEY))

    async def test_stream_interrupted_delivery_never_checkpoints(self):
        provider = self.stream_provider()
        runtime = provider.runtime
        checkpoint = self.enterContext(patch.object(
            runtime, "checkpoint_resumable", wraps=runtime.checkpoint_resumable,
        ))
        for mode in ("chunk", "abort", "throw", "cancel"):
            with self.subTest(mode=mode):
                signal = asyncio.Event()
                stream = provider.text_chat_stream(
                    prompt="合成输入", session_id="宿主会话", conversation_id="对话编号",
                    abort_signal=signal,
                )
                async with asyncio.timeout(10), aclosing(stream):
                    async for response in stream:
                        if mode == "chunk" or not response.is_chunk:
                            break
                    else:
                        self.fail("缺少预期的响应帧")
                    self.assertEqual(response.is_chunk, mode == "chunk")
                    if mode == "abort":
                        signal.set()
                    elif mode == "cancel":
                        with self.assertRaises(asyncio.CancelledError):
                            await stream.athrow(asyncio.CancelledError())
                    elif mode == "throw":
                        with self.assertRaises(AgyError):
                            await stream.athrow(AgyError("UPSTREAM", "合成异常"))
                checkpoint.assert_not_called()
                self.assertFalse(runtime.active_leases or runtime.entry_locks)
                self.assertFalse(any(s.resume_clean for s in runtime.sessions.values()))
        await provider.terminate()
        self.assertIsNone(runtime.resume_store.get(KEY))
        self.assertFalse(list(runtime.resume_root.glob("slot-*")))

    async def test_stream_final_construction_failure_does_not_ack_queued_done(self):
        provider = self.stream_provider()
        runtime = provider.runtime
        module = sys.modules["agy_provider.provider"]
        response_type = module.LLMResponse
        turn = None

        def fail_final(**kwargs):
            nonlocal turn
            if not kwargs["is_chunk"]:
                turn = runtime.turns[KEY]
                raise RuntimeError("合成构造错误")
            return response_type(**kwargs)

        with patch.object(module, "LLMResponse", fail_final), self.assertRaises(AgyError) as error:
            await self.runner_step(
                provider, prompt="合成输入", abort_signal=asyncio.Event(),
                func_tool=SimpleNamespace(tools=[_tool("lookup")]),
            )
        self.assertTrue(error.exception.no_retry and error.exception.no_fallback)
        self.assertFalse(turn.done_delivered.is_set())
        self.assertTrue(turn.task.done() and turn.watcher.done())
        self.assertFalse(runtime.turns or runtime.active_leases or runtime.entry_locks)
        await provider.terminate()
        self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_stream_abort_during_done_cleanup_prevents_checkpoint(self):
        provider = self.stream_provider()
        runtime = provider.runtime
        signal = asyncio.Event()

        async def events(client, prompt, broker):
            yield Event("text", "合成输出")
            yield Event("done", result={"stopReason": "end_turn"})
            signal.set()

        with (patch("agy_provider.sessions.tool_events", events),
              patch.object(runtime, "checkpoint_resumable", wraps=runtime.checkpoint_resumable) as checkpoint,
              self.assertRaises(asyncio.CancelledError)):
            await self.runner_step(provider, prompt="合成输入", abort_signal=signal)
        checkpoint.assert_not_called()
        self.assertFalse(runtime.active_leases or runtime.entry_locks)
        await provider.terminate()
        self.assertIsNone(runtime.resume_store.get(KEY))

    async def test_native_run_chat_requires_stable_conversation(self):
        with patch.dict(sys.modules, _load_provider_module(self.root)):
            sys.modules.pop("agy_provider.provider", None)
            module = importlib.import_module("agy_provider.provider")
            self.addCleanup(module.configure, Settings())
            module.configure(self.settings)
            provider = module.AgyProvider(
                {"id": "provider", "model": "gemini-test", "agy_history_id": "a" * 32}, {},
            )
            self.addAsyncCleanup(provider.terminate)
            runtime = provider.runtime
            run_id = "agy-native-run:本轮"
            with (patch.object(runtime, "try_resume") as resume,
                  patch.object(runtime, "checkpoint_resumable") as checkpoint):
                await provider.text_chat(prompt="合成输入", session_id=run_id)
                resume.assert_not_called()
                checkpoint.assert_not_called()
            transient = runtime.sessions[digest([run_id, None])]
            self.assertFalse(transient.persistable)
            self.assertIsNone(transient.slot_lease)
            await provider.text_chat(prompt="合成输入", session_id=run_id, conversation_id="稳定标识")
            stable_key = digest([run_id, "稳定标识"])
            self.assertTrue(runtime.sessions[stable_key].resume_clean)
            await provider.terminate()
            self.assertIsNone(runtime.resume_store.get(digest([run_id, None])))
            self.assertIsNotNone(runtime.resume_store.get(stable_key))

    async def test_persistent_cleanup_failure_preserves_replay_barriers(self):
        for resume in (True, False):
            with self.subTest(resume=resume):
                if resume:
                    await self.suspend()
                runtime = self.runtime()
                error = AgyError("REGION", "地区受限", no_retry=True, no_fallback=True)
                method = "resume_session" if resume else "new_session"
                triggered = False
                cleanup_failures = 0
                original_close = Session.close_unlocked

                async def trigger_error(*args, **kwargs):
                    nonlocal triggered
                    triggered = True
                    raise error

                async def fail_after_error(session):
                    nonlocal cleanup_failures
                    if triggered:
                        cleanup_failures += 1
                        raise PermissionError("模拟持续清理失败")
                    await original_close(session)

                with (patch.object(AcpClient, method, side_effect=trigger_error),
                      patch.object(Session, "close_unlocked", fail_after_error),
                      self.assertRaises(AgyError) as caught):
                    await self.turn(runtime, request(self.history) if resume else request())
                self.assertGreaterEqual(cleanup_failures, 2)
                self.assertIs(caught.exception, error)
                self.assertEqual(caught.exception.code, "REGION")
                self.assertTrue(caught.exception.no_retry and caught.exception.no_fallback)
                # 测试收尾时已恢复原 close_unlocked，确保后台任务与目录完整清理。
                await runtime.close()

    async def test_delayed_clean_save_does_not_overwrite_newer_binding(self):
        rt_a = self.runtime()
        rt_b = self.runtime()
        sess_a = await self.turn(rt_a)
        old_record = sess_a.resume_pending_record
        self.assertIsNotNone(old_record)
        slot_a = old_record.slot_id
        home_a = sess_a.home

        # 实例 B 完成更新一轮并正常关闭，写入更新的 slot_b。
        sess_b = await self.turn(rt_b)
        self.assertIsNotNone(sess_b.resume_pending_record)
        newer_time = old_record.updated_at + 10.0
        sess_b.resume_pending_record = replace(
            sess_b.resume_pending_record,
            updated_at=newer_time,
            expires_at=newer_time + RESUME_TTL_SECONDS,
        )
        slot_b = sess_b.resume_pending_record.slot_id
        home_b = sess_b.home
        self.assertNotEqual(slot_a, slot_b)
        await rt_b.close()

        # 实例 A 随后延迟正常关闭，尝试保存较旧检查点，必须被拒绝且不误删 slot_b。
        await rt_a.close()
        stored = rt_b.resume_store.get(KEY)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.slot_id, slot_b)
        self.assertTrue(home_b.exists())
        self.assertFalse(home_a.exists())

    async def test_queued_turn_after_pool_eviction_does_not_hit_stale_watermark(self):
        # 第一轮持锁期间第二轮进入排队，随后第一轮完成并经 pool_evicted 落盘；
        # 第二轮获得租约后即使因墓碑跳过 try_resume 也不应误触更新绑定冲突。
        from agy_provider import sessions as agy_sessions

        runtime = self.runtime(max_sessions=1, max_concurrent=1)
        await runtime.initialize_resume()
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        original_events = agy_sessions.tool_events
        turn_calls = 0

        async def gated_events(client, prompt, broker):
            nonlocal turn_calls
            turn_calls += 1
            if turn_calls == 1:
                first_entered.set()
                await release_first.wait()
            async for ev in original_events(client, prompt, broker):
                yield ev

        evicted_slot = None
        evicted_home = None
        observed_before_delete = []
        original_delete = runtime.resume_store.delete

        def spy_delete(session_key, *args, **kwargs):
            if kwargs.get("require_revoked"):
                observed_before_delete.append(runtime.resume_store.get(session_key))
            return original_delete(session_key, *args, **kwargs)

        with (patch.object(agy_sessions, "tool_events", gated_events),
              patch.object(runtime.resume_store, "delete", side_effect=spy_delete)):
            first_task = asyncio.create_task(self.turn(runtime, request(), key=KEY))
            await asyncio.wait_for(first_entered.wait(), 5)

            # 第二轮早于第一轮落盘即进入排队，并在拿到租约前遭遇同池淘汰与墓碑。
            queued_task = asyncio.create_task(self.turn(runtime, request(), key=KEY))
            for _ in range(50):
                if runtime.callers >= 1:
                    break
                await asyncio.sleep(0.01)
            self.assertGreaterEqual(runtime.callers, 1)

            original_release = runtime._release
            evicted_once = False

            async def release_then_evict(k, sess, temp):
                nonlocal evicted_once, evicted_slot, evicted_home
                if not evicted_once and k == KEY and sess.resume_pending_record is not None:
                    evicted_once = True
                    # 模拟比第二轮入队时间更晚（甚至同秒微增）的落盘时间戳。
                    later = time.time() + 0.05
                    sess.resume_pending_record = replace(
                        sess.resume_pending_record,
                        updated_at=later,
                        expires_at=later + RESUME_TTL_SECONDS,
                    )
                    runtime._last_checkpoint_wall[sess.resume_pending_record.session_key] = later
                    evicted_slot = sess.resume_pending_record.slot_id
                    evicted_home = sess.home
                    async with runtime.pool:
                        sess.busy = False
                        runtime._retire(k, sess, "pool_evicted")
                        # 写入墓碑以强制第二轮跳过 try_resume，直接走发包前 strict discard。
                        runtime.telemetry.record_eviction(k, "manual_rebuild")
                await original_release(k, sess, temp)

            with patch.object(runtime, "_release", side_effect=release_then_evict):
                release_first.set()
                await asyncio.wait_for(first_task, 10)
                second = await asyncio.wait_for(queued_task, 10)

        self.assertIsNotNone(evicted_slot)
        self.assertTrue(any(rec and rec.slot_id == evicted_slot for rec in observed_before_delete))
        self.assertEqual(second.turn_counter, 1)
        self.assertIsNone(runtime.resume_store.get(KEY))
        self.assertIsNotNone(evicted_home)
        self.assertFalse(evicted_home.exists())

        # 若在拿到租约后、发包前由外部写入更晚的冲突记录，仍必须 fail-closed 阻断发包。
        external_rt = self.runtime()
        ext_sess = await self.turn(external_rt, request(), key=KEY)
        future_ts = time.time() + 30.0
        ext_sess.resume_pending_record = replace(
            ext_sess.resume_pending_record,
            updated_at=future_ts,
            expires_at=future_ts + RESUME_TTL_SECONDS,
        )
        await external_rt.close()
        prompt_count_before = len(self.events("prompt"))
        with self.assertRaises(AgyError) as caught:
            await self.turn(runtime, request(self.history), key=KEY)
        self.assertEqual(caught.exception.code, "CLOSED")
        self.assertTrue(caught.exception.no_retry)
        self.assertEqual(len(self.events("prompt")), prompt_count_before)
        await runtime.close()

    def test_index_byte_budget_evicts_lru_and_rejects_oversized_write(self):
        store = ResumeStore(self.root / "budget", max_slots=16)

        def make_entry(tag: str, updated_at: float):
            slot, home, lease = store.allocate_slot()
            lease.release()
            record = PersistedSessionRecord.from_dict({
                "schema_version": session_resume.RESUME_SCHEMA_VERSION,
                "slot_id": slot,
                "acp_session_id": f"sess-{tag}",
                "session_key": digest(["key", tag]),
                "provider_id_hash": digest("p"),
                "instance_identity": "inst",
                "auth_epoch": "a" * 32,
                "auth_bridge": False,
                "cli_identity": ["fake", 1, 2, 3, 4, 5],
                "cli_version": "1.6.1",
                "tier_id": "free",
                "policy_fingerprint": digest("pol"),
                "system_hash": digest("sys"),
                "system_structured": False,
                "agents_md_hash": digest("agents"),
                "model": "gemini-test",
                "effort": "high",
                "tool_hash": "",
                "allow_builtins": False,
                "read_allowed": False,
                "search_allowed": False,
                "has_mcp": False,
                "had_transient": False,
                "turn_counter": 1,
                "host_expected": [digest(f"h-{tag}-{i}") for i in range(4)],
                "sent_window_hashes": [digest(f"w-{tag}-{i}") for i in range(4)],
                "sent_window_omitted": 0,
                "sent_window_hash": digest("win"),
                "created_at": updated_at,
                "updated_at": updated_at,
                "expires_at": updated_at + RESUME_TTL_SECONDS,
            })
            self.assertIsNotNone(record)
            return record, home

        r1, h1 = make_entry("one", 100.0)
        r2, h2 = make_entry("two", 200.0)
        r3, h3 = make_entry("three", 300.0)
        two_bytes = len(session_resume._encode_index({r1.session_key: r1, r2.session_key: r2}))
        three_bytes = len(session_resume._encode_index({
            r1.session_key: r1, r2.session_key: r2, r3.session_key: r3,
        }))
        self.assertGreater(three_bytes, two_bytes)

        with patch.object(session_resume, "_INDEX_LIMIT", two_bytes + 64):
            store.save(r1)
            store.save(r2)
            evicted = store.save(r3)
            self.assertEqual(evicted, [r1.slot_id])
            self.assertFalse(h1.exists())
            self.assertTrue(h2.exists() and h3.exists())
            self.assertLessEqual(store.index.stat().st_size, two_bytes + 64)
            reloaded = ResumeStore(self.root / "budget", max_slots=16)
            self.assertIsNone(reloaded.get(r1.session_key))
            self.assertIsNotNone(reloaded.get(r2.session_key))
            self.assertIsNotNone(reloaded.get(r3.session_key))

            # 若其他旧槽位受保护导致无法淘汰至预算内，应拒绝写入且保留既有有效索引。
            r4, _ = make_entry("four", 400.0)
            before = store.index.read_bytes()
            with self.assertRaises(ValueError):
                store.save(r4, protected_slots={r2.slot_id, r3.slot_id})
            self.assertEqual(store.index.read_bytes(), before)

    def test_max_slots_rejects_when_all_existing_slots_protected_or_locked(self):
        store = ResumeStore(self.root / "max-slots", max_slots=1)

        def make_entry(tag: str, updated_at: float, *, slot_id: str | None = None):
            if slot_id is None:
                slot, _, lease = store.allocate_slot()
                lease.release()
            else:
                slot = slot_id
            return PersistedSessionRecord.from_dict({
                "schema_version": session_resume.RESUME_SCHEMA_VERSION,
                "slot_id": slot,
                "acp_session_id": f"sess-{tag}",
                "session_key": digest(["max-slots", tag]),
                "provider_id_hash": digest("p"),
                "instance_identity": "inst",
                "auth_epoch": "a" * 32,
                "auth_bridge": False,
                "cli_identity": ["fake", 1, 2, 3, 4, 5],
                "cli_version": "1.6.1",
                "tier_id": "free",
                "policy_fingerprint": digest("pol"),
                "system_hash": digest("sys"),
                "system_structured": False,
                "agents_md_hash": digest("agents"),
                "model": "gemini-test",
                "effort": "high",
                "tool_hash": "",
                "allow_builtins": False,
                "read_allowed": False,
                "search_allowed": False,
                "has_mcp": False,
                "had_transient": False,
                "turn_counter": 1,
                "host_expected": [digest(f"h-{tag}")],
                "sent_window_hashes": [],
                "sent_window_omitted": 0,
                "sent_window_hash": "",
                "created_at": updated_at,
                "updated_at": updated_at,
                "expires_at": updated_at + RESUME_TTL_SECONDS,
            })

        r1 = make_entry("one", 200.0)
        store.save(r1)
        before = store.index.read_bytes()

        # 所有旧槽位受保护时不得突破 max_slots 写入。
        r2 = make_entry("two", 300.0)
        with self.assertRaises(ValueError):
            store.save(r2, protected_slots={r1.slot_id})
        self.assertEqual(store.index.read_bytes(), before)

        # 所有旧槽位被 SlotLease 占用时同样拒绝突破 max_slots 写入。
        held = SlotLease.try_acquire(store.root, r1.slot_id)
        self.assertIsNotNone(held)
        try:
            with self.assertRaises(ValueError):
                store.save(r2)
            self.assertEqual(store.index.read_bytes(), before)
        finally:
            held.release()

        # 同槽位较旧时间戳同样拒绝回退覆盖。
        older_same_slot = replace(
            r1, updated_at=100.0, created_at=100.0, expires_at=100.0 + RESUME_TTL_SECONDS,
        )
        with self.assertRaises(ValueError):
            store.save(older_same_slot)
        self.assertEqual(store.index.read_bytes(), before)
