"""PR-A 全仓安全隔离、模型选择、统计准确性与敏感扫描回归测试。"""

import asyncio
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401
from agy_provider import auth, media, models, paths, process, routing
from agy_provider.admin_commands import usage_text
from agy_provider.config import Settings
from agy_provider.daily_usage import DailyUsage
from agy_provider.errors import AgyError
from agy_provider.failure_events import FailureJournal
from agy_provider.failure_guard import FailureGuard
from agy_provider.system_prompt import filter_host_capabilities
from agy_provider.telemetry import TelemetryTracker, format_cost_report
from agy_provider.tools import ToolSnapshot
from tools import check_sensitive


class AuditSecurityRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_route03_contradictory_model_receipt_is_rejected(self):
        class FakeClient:
            def __init__(self):
                self.session_id = "s1"
                self.settings = Settings()
                self.confirmed_model = None

            async def request(self, method, params, timeout):
                assert method == "session/set_model"
                return {"models": {"currentModelId": "gemini-wrong"}}

            async def set_option(self, opt_id, value):
                if opt_id == "thought_level":
                    return {
                        "configOptions": [
                            {"id": "model", "category": "model", "currentValue": "gemini-wrong"},
                            {"id": "thought_level", "category": "thought_level", "currentValue": value},
                        ]
                    }
                return {"configOptions": [{"id": "model", "category": "model", "currentValue": value}]}

        client = FakeClient()
        result_legacy = {
            "models": {
                "currentModelId": "gemini-a",
                "availableModels": [{"modelId": "gemini-a"}, {"modelId": "gemini-b"}],
            }
        }
        with self.assertRaises(AgyError) as ctx:
            await models.select(client, result_legacy, "gemini-b", "default")
        self.assertEqual(ctx.exception.code, "MODEL")

        result_modern = {
            "configOptions": [
                {
                    "id": "model",
                    "category": "model",
                    "currentValue": "gemini-b",
                    "options": [{"value": "gemini-b", "name": "Gemini B"}],
                },
                {
                    "id": "thought_level",
                    "category": "thought_level",
                    "currentValue": "low",
                    "options": [{"value": "low"}, {"value": "high"}],
                },
            ]
        }
        with self.assertRaises(AgyError) as ctx2:
            await models.select(client, result_modern, "gemini-b", "high")
        self.assertEqual(ctx2.exception.code, "MODEL")

    async def test_sec01_ipv6_site_local_and_reserved_addresses_rejected(self):
        loop = asyncio.get_running_loop()
        for raw in ("fec0::1", "127.0.0.1", "::1", "169.254.169.254", "::ffff:10.0.0.1"):
            with self.subTest(addr=raw):
                fake_records = [(0, 0, 0, "", (raw, 443))]
                with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=fake_records)):
                    with self.assertRaises(AgyError) as ctx:
                        await media._resolve("example.test", 443)
                    self.assertEqual(ctx.exception.code, "IMAGE_SSRF")
        # 公网对照地址必须放行
        for pub in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
            with self.subTest(pub=pub):
                fake_records = [(0, 0, 0, "", (pub, 443))]
                with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=fake_records)):
                    resolved = await media._resolve("example.test", 443)
                    self.assertEqual(resolved, pub)

    @unittest.skipIf(os.name == "nt", "POSIX 凭据权限位检查")
    def test_sec03_posix_auth_bridge_rejects_world_or_group_readable_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "user_home"
            parent = home / ".gemini" / "antigravity-cli"
            parent.mkdir(parents=True, mode=0o700)
            os.chmod(home, 0o700)
            os.chmod(home / ".gemini", 0o700)
            os.chmod(parent, 0o700)
            creds = parent / "antigravity-oauth-token"
            creds.write_text('{"placeholder": true}', encoding="utf-8")
            os.chmod(creds, 0o644)
            iso = root / "iso"
            (iso / "agy").mkdir(parents=True, mode=0o700)
            with patch.object(Path, "home", return_value=home):
                with self.assertRaises(AgyError) as ctx:
                    auth.bridge_auth(iso)
                self.assertEqual(ctx.exception.code, "AUTH_BRIDGE")
                os.chmod(creds, 0o600)
                auth.bridge_auth(iso)
                self.assertTrue((iso / "agy" / "antigravity-oauth-token").is_symlink())

    def test_sec03_windows_reparse_point_rejected(self):
        if os.name != "nt":
            self.skipTest("仅 Windows 检查重解析点属性")
        fake_reparse = SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        fake_missing = SimpleNamespace()
        fake_normal = SimpleNamespace(st_file_attributes=0)
        self.assertTrue(auth._reparse_point(fake_reparse))
        self.assertTrue(auth._reparse_point(fake_missing))
        self.assertFalse(auth._reparse_point(fake_normal))

    @unittest.skipIf(os.name == "nt", "POSIX 私有模式检查")
    def test_sec05_daily_usage_and_failure_journal_reject_world_readable_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "stats"
            root.mkdir(mode=0o755)
            db_path = root / "daily-usage-v1.sqlite3"
            sqlite3.connect(db_path).close()
            os.chmod(db_path, 0o644)
            daily = DailyUsage(root)
            with self.assertRaises(OSError):
                daily.snapshot(30)

            j_path = root / "failure-events-v1.json"
            j_path.write_text("{}", encoding="utf-8")
            os.chmod(j_path, 0o644)
            journal = FailureJournal(root, {"AUTH"})
            try:
                self.assertEqual(journal.storage_state, "unavailable")
            finally:
                journal.close()

    def test_stat04_daily_usage_remains_readable_and_persists_partial_data_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "daily_ok"
            daily = DailyUsage(root)
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                rec = {
                    "recorded_at": now_iso,
                    "model": "gemini-test",
                    "status": "ok",
                    "input_other": 10,
                    "input_cached": 2,
                    "output": 5,
                    "usage_status": "reported",
                }
                daily.record(rec)
                snap1 = daily.snapshot(30)
                self.assertFalse(snap1["partial_data"])
                self.assertEqual(snap1["partial_days"], [])
                self.assertEqual(len(snap1["days"]), 1)

                with patch.object(daily, "_check_storage", side_effect=sqlite3.OperationalError("locked")):
                    daily.record(rec)
                snap2 = daily.snapshot(30)
                self.assertTrue(snap2["partial_data"])
                self.assertEqual(len(snap2["partial_days"]), 1)
                self.assertIn("可能不完整", usage_text(snap2))
            finally:
                daily.close()

            # 重启重新打开后，受影响日期的 partial_data 标记仍须持久化保留。
            reopened = DailyUsage(root)
            try:
                snap3 = reopened.snapshot(30)
                self.assertTrue(snap3["partial_data"])
                self.assertEqual(len(snap3["partial_days"]), 1)
                self.assertIn("可能不完整", usage_text(snap3))
            finally:
                reopened.close()

    def test_sec06_skipped_tool_snapshot_omits_raw_tool_name(self):
        bad_tool = SimpleNamespace(
            name="PRIVATE_CANARY_TOOL",
            description="desc",
            parameters={"type": "object", "properties": {"a": {"$ref": "#/defs/x"}}},
        )
        snap = ToolSnapshot(SimpleNamespace(tools=[bad_tool]))
        self.assertEqual(len(snap.skipped), 1)
        self.assertNotIn("PRIVATE_CANARY_TOOL", snap.skipped[0])

    async def test_sec09_discover_cache_key_does_not_retain_plaintext_proxy_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / ("agy.exe" if os.name == "nt" else "agy")
            exe.write_bytes(b"bin")
            secret = "CanaryVal_" + "9911"
            proxy = "http://" + "ops" + ":" + secret + "@127.0.0.1:7890"
            settings = Settings(command=str(exe), proxy_mode="custom", proxy_url=proxy)
            process._DISCOVER_CACHE.clear()
            with patch.object(process, "resolve_binary", return_value=str(exe)), patch.object(
                process, "capture", new_callable=AsyncMock, return_value="1.5.20 --gemini-dir --app-data-dir"
            ):
                await process.discover(settings)
            self.assertTrue(process._DISCOVER_CACHE)
            for key in process._DISCOVER_CACHE:
                self.assertNotIn(secret, repr(key))
            process._DISCOVER_CACHE.clear()

    def test_sec10_declared_mime_normalizes_and_bounds_length(self):
        self.assertEqual(
            media._declared_mime("IMAGE/PNG; charset=utf-8; tag=CANARY_123"),
            "image/png",
        )
        with self.assertRaises(AgyError) as ctx:
            media._declared_mime("image/png; " + "a" * 300)
        self.assertEqual(ctx.exception.code, "IMAGE_MIME")

    async def test_sec11_empty_dedupe_is_scoped_to_session_key(self):
        guard = FailureGuard()
        guard.record_failure(
            ("p1", "gemini-test"), "fp1", "EMPTY",
            origin_turn_id="t1", logical_request_id="local-1", session_key="sess-A", empty_ttl=60,
        )
        same = await guard.check(("p1", "gemini-test"), "fp1", "local-1", session_key="sess-A", empty_ttl=60)
        self.assertFalse(same.allowed)
        other = await guard.check(("p1", "gemini-test"), "fp2", "local-1", session_key="sess-B", empty_ttl=60)
        self.assertTrue(other.allowed)

    def test_sec12_fenced_local_execution_environment_example_is_preserved(self):
        prompt = (
            "你是一个助手。\n"
            "```xml\n"
            '<execution_environment runtime="local">\n'
            "## Shell and sessions\n"
            "Local computer tools are available subject to your role's file and execution permissions.\n"
            "示例说明内容\n"
            "</execution_environment>\n"
            "```\n"
            "请遵守以上人格。"
        )
        filtered = filter_host_capabilities(prompt)
        self.assertIn("示例说明内容", filtered)
        self.assertIn('<execution_environment runtime="local">', filtered)

    def test_stat02_cost_report_marks_unobserved_cache_tokens_as_unknown(self):
        tracker = TelemetryTracker()
        m = tracker.start_turn(
            provider="p1", session_key_raw="s1", mode="chat", model="gemini-test", effort="default"
        )
        m.request_sent = True
        m.observe_usage({"usage": {"inputTokens": 120, "outputTokens": 30}}, source="acp_terminal")
        m.finish(status="ok")
        summary = tracker.summarize()
        self.assertIsNone(summary["total_input_cached"])
        report = format_cost_report(
            [{"provider_id": "p1", "model": "gemini-test", "tools_mode": "chat",
              "effective_mode": "chat", "summary": summary,
              "pool": {"active_sessions": 0, "max_sessions": 4, "live_processes": 0, "active_tool_turns": 0}}],
            {"session_reuse_mode": "strict", "history_bytes": 160000, "enable_tools": False,
             "cost_log_enabled": False, "empty_dedupe_ttl": 30, "quota_cooldown": 60},
        )
        self.assertIn("缓存 未知", report)
        self.assertNotIn("缓存 0", report)

    def test_fs01_cleanup_stale_dirs_counts_only_actually_removed_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stale = root / "preflight-old"
            stale.mkdir()
            old_ts = 1000.0
            os.utime(stale, (old_ts, old_ts))
            with patch("shutil.rmtree", return_value=None):
                removed = paths.cleanup_stale_dirs(root, now=10000.0, min_age_seconds=60)
            self.assertEqual(removed, 0)
            removed2 = paths.cleanup_stale_dirs(root, now=10000.0, min_age_seconds=60)
            self.assertEqual(removed2, 1)
            self.assertFalse(stale.exists())

    def test_ci01_02_03_sensitive_scanner_no_echo_no_symlink_and_per_match_exemption(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sample = base / "mixed.txt"
            phone = "138" + "1234" + "5678"
            fake_proxy = "http://" + "user:fake-password" + "@127.0.0.1:7890"
            sample.write_text(f"redacted_example {fake_proxy} phone={phone}\n", encoding="utf-8")
            hits = check_sensitive.scan(sample)
            self.assertTrue(hits)
            joined = "\n".join(hits)
            self.assertNotIn("138123", joined)
            self.assertNotIn("5678", joined)

            subprocess.run(["git", "init", "-q"], cwd=base, check=True)
            subprocess.run(["git", "config", "user.email", "test-bot"], cwd=base, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=base, check=True)
            scanner = str(Path(__file__).resolve().parents[1] / "tools" / "check_sensitive.py")

            # 1) 干净暂存区必须返回 0
            clean_file = base / "readme.txt"
            clean_file.write_text("hello world\n", encoding="utf-8")
            subprocess.run(["git", "add", "readme.txt"], cwd=base, check=True)
            proc_clean = subprocess.run(
                [sys.executable, scanner, "--staged"],
                cwd=base, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(proc_clean.returncode, 0, proc_clean.stdout + proc_clean.stderr)
            self.assertIn("无命中", proc_clean.stdout)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=base, check=True)

            # 2) 暂存含敏感内容后将工作树改干净，--staged 必须返回 1 并输出脱敏命中（绝非异常崩溃）
            tracked = base / "secret.txt"
            tok = "gho_" + "Z" * 26
            tracked.write_text(f"token={tok}\n", encoding="utf-8")
            subprocess.run(["git", "add", "secret.txt"], cwd=base, check=True)
            tracked.write_text("clean\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, scanner, "--staged"],
                cwd=base, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("SENSITIVE: secret.txt:1 [secret]", proc.stderr)
            self.assertNotIn(tok[:8], proc.stdout + proc.stderr)

            # 3) 重命名（R）场景下同样能被 --staged 扫描命中
            subprocess.run(["git", "add", "secret.txt"], cwd=base, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add clean"], cwd=base, check=True)
            tracked.write_text(f"token={tok}\n", encoding="utf-8")
            subprocess.run(["git", "mv", "secret.txt", "renamed.txt"], cwd=base, check=True)
            subprocess.run(["git", "add", "renamed.txt"], cwd=base, check=True)
            proc_rename = subprocess.run(
                [sys.executable, scanner, "--staged"],
                cwd=base, capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(proc_rename.returncode, 1, proc_rename.stdout + proc_rename.stderr)
            self.assertIn("SENSITIVE: renamed.txt:1 [secret]", proc_rename.stderr)

    async def test_route_reload_preserves_implicit_default_and_handles_bad_modalities(self):
        class FakeConf(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.saves = 0

            def save_config(self):
                self.saves += 1

        def make_inst(row):
            cfg = dict(row)
            return SimpleNamespace(provider_config=cfg, get_model=lambda c=cfg: c.get("model", ""))

        row_acp = {
            "id": "acp_first",
            "type": "agy_acp",
            "enable": True,
            "model": "gemini-a",
            "modalities": 1,  # 畸形非列表配置，绝不能抛 TypeError
            "custom_extra_body": {"agy_thought_level": "default", "agy_tools_mode": "inherit"},
        }
        row_other = {
            "id": "openai_second",
            "type": "openai_chat_completion",
            "enable": True,
            "model": "gpt-test",
            "modalities": ["text"],
        }
        conf = FakeConf({
            "provider": [row_acp, row_other],
            "provider_sources": [{"id": "agy_acp", "type": "agy_acp"}],
            "agent_runner": {"runner_type": "local", "config": {"model": {"provider_id": ""}}},
        })

        class FakeManager:
            def __init__(self):
                self.resource_lock = asyncio.Lock()
                self.reload_lock = asyncio.Lock()
                self.acm = SimpleNamespace(default_conf=conf, get_conf=lambda _u=None: conf, confs={"default": conf})
                inst_a = make_inst(row_acp)
                inst_b = make_inst(row_other)
                self.provider_insts = [inst_a, inst_b]
                self.inst_map = {"acp_first": inst_a, "openai_second": inst_b}
                self.curr_provider_inst = inst_a
                self.providers_config = conf["provider"]

            def get_merged_provider_config(self, row):
                return dict(row)

            def _resolve_using_provider(self, _ptype, _umo, _pid):
                pid = conf["agent_runner"]["config"]["model"].get("provider_id")
                return self.inst_map.get(pid) or (self.provider_insts[0] if self.provider_insts else None)

            async def reload(self, row):
                # 模拟 AstrBot 4.29.4 reload：先移除并把新实例追加到 provider_insts 末尾
                pid = row["id"]
                old = self.inst_map.pop(pid, None)
                if old in self.provider_insts:
                    self.provider_insts.remove(old)
                if old is self.curr_provider_inst:
                    self.curr_provider_inst = None
                if row.get("enable"):
                    fresh = make_inst(row)
                    self.inst_map[pid] = fresh
                    self.provider_insts.append(fresh)
                if self.curr_provider_inst is None and self.provider_insts:
                    self.curr_provider_inst = self.provider_insts[0]

        mgr = FakeManager()
        settings = Settings(enable_tools=False, enable_images=False)
        entities_mod = SimpleNamespace(ProviderType=SimpleNamespace(CHAT_COMPLETION="chat_completion"))
        with patch.dict(sys.modules, {"astrbot.core.provider.entities": entities_mod}):
            # 1) 诊断包含 modalities: 1 时不能抛 TypeError
            info = routing.inspect_acp_provider(mgr, row_acp, settings)
            self.assertIn("MODALITIES_DRIFT", info["config_errors"])

            # 2) repair_acp_providers 重载首项 ACP 后，隐式默认路由必须维持在 acp_first 而不能静默切到 openai_second
            repaired = await routing.repair_acp_providers(mgr, settings, source_id="agy_acp")
            self.assertEqual(repaired, ["acp_first"])
            self.assertEqual(mgr.provider_insts[0].provider_config["id"], "acp_first")
            self.assertEqual(mgr.curr_provider_inst.provider_config["id"], "acp_first")
            self.assertEqual(routing.routing_snapshot(mgr)["resolved_primary_id"], "acp_first")

            # 3) 当宿主 provider_insts 非可变列表无法维持顺序时，必须在写入配置前拒绝操作
            row_acp["modalities"] = ["text", "audio"]
            mgr.provider_insts = tuple(mgr.provider_insts)
            saves_before = conf.saves
            with self.assertRaises(AgyError) as ctx:
                await routing.repair_acp_providers(mgr, settings, source_id="agy_acp")
            self.assertEqual(ctx.exception.code, "ROUTE_MISMATCH")
            self.assertEqual(conf.saves, saves_before)
            self.assertEqual(row_acp["modalities"], ["text", "audio"])


if __name__ == "__main__":
    unittest.main()
