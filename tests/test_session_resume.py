"""跨进程恢复、干净挂起、身份失效和目录安全的离线回归。"""

import asyncio
import importlib
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import astrbot_stub
from tests.fixture_env import fake_cli_controls
from tests.test_tools_mode import _load_provider_module, _tool

from agy_provider.config import Settings
from agy_provider.errors import AgyError, classified_error
from agy_provider.messages import digest, normalize
from agy_provider.models import select
from agy_provider.onboarding import Onboarding
from agy_provider.process import LaunchInfo
from agy_provider.session_admin import rebuild_session, session_snapshot
from agy_provider.session_policy import check_persisted_reuse, match_persisted_binding
from agy_provider.session_resume import (
    MAX_HOST_EXPECTED_HASHES, RESUME_TTL_SECONDS, PersistedSessionRecord, ResumeStore,
    current_epoch, file_sha256, is_safe_session_id, is_safe_slot_id, is_sha256_hex,
    rotate_epoch, scrub_auth_file, verify_persisted_home,
)
from agy_provider.sessions import Runtime, Session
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
        self.runtime(experimental_session_resume=False)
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
            await client.close_session()
            send.assert_not_called()
            client.supports_close = True
            await asyncio.wait_for(client.close_session(0.01), 1)
            send.assert_awaited_once_with("session/close", {"sessionId": "sid"}, 0.01)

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
            slot, path = store.allocate_slot()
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

    async def test_path_validation_and_auth_directory_failure(self):
        for invalid in (None, ".", "..", "a..b", "../sid", "C:drive", "a/b", "a\\b", "a" * 129):
            self.assertFalse(is_safe_session_id(invalid))
            self.assertFalse(is_safe_slot_id(invalid))
            self.assertFalse(is_sha256_hex(invalid))
        self.assertTrue(is_safe_session_id("a.B-_1"))
        store = ResumeStore(self.root / "resume")
        slot, home = store.allocate_slot()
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
        slot, home = store.allocate_slot()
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
        for target in ("scrub", "save"):
            runtime = self.runtime()
            session = await self.turn(runtime)
            home = session.home
            (home / "agy" / AUTH_NAME).touch()
            failure = (patch("agy_provider.sessions.scrub_auth_file", side_effect=OSError())
                       if target == "scrub" else patch.object(runtime.resume_store, "save", side_effect=OSError()))
            with failure:
                await runtime.close()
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
        service = SimpleNamespace(root=self.root, auth_epoch=0, cached_models=[],
                                  efforts_by_model={}, quota=Mock())
        epoch = current_epoch(self.root)
        old_runtime = SimpleNamespace(invalidate_model_cache=Mock())
        with patch("agy_provider.onboarding.active_instances", return_value=[
            SimpleNamespace(runtime=runtime), SimpleNamespace(runtime=old_runtime),
        ]):
            Onboarding._auth_changed(service)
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
        _, orphan = runtime.resume_store.allocate_slot()
        (orphan / "agy").mkdir()
        (orphan / "agy" / AUTH_NAME).touch()
        (orphan / "workspace").mkdir()
        restarted = self.runtime()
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
