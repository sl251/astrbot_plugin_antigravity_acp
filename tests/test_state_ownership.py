"""验证工具账本的跨轮防重放及共享注册表的导入与兼容边界。"""

import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from tests import astrbot_stub  # 安装离线宿主日志替身。
from agy_provider.builtin_tools import BuiltinDenied
from agy_provider.config import Settings
from agy_provider.messages import normalize
from agy_provider.session_policy import classify_rebuild
from agy_provider.tools import ToolBroker, ToolSnapshot


class ToolLedgerOwnershipTests(unittest.TestCase):
    def test_turn_cleanup_preserves_replay_guards_and_existing_ledger_objects(self):
        broker = ToolBroker(ToolSnapshot(None), Settings(enable_tools=True))
        broker.read_workspace = Path("synthetic-workspace")
        broker.seen.add(("str", "mcp-used"))
        broker.read_decisions.update({"read-used": True, "read-denied": False})
        broker.search_seen.add("search-used")
        ledgers = {name: getattr(broker, name) for name in (
            "notifications", "read_calls", "read_args", "read_decisions",
            "search_calls", "search_seen", "search_args", "seen",
        )}
        callback = Mock()
        broker.begin_turn(on_builtin_call=callback)
        broker.active_snapshot = ToolSnapshot(None)
        broker.count, broker.result_bytes = 3, 1024
        broker.notifications["mcp-current"] = ("echo", "pending")
        broker.read_calls["read-current"] = ("synthetic.txt", "pending")
        broker.read_args["read-current"] = "read-digest"
        broker.search_calls["search-current"] = "in_progress"
        broker.search_args["search-current"] = "search-digest"
        broker.end_turn()
        self.assertIs(broker.active_snapshot, broker.snapshot)
        self.assertIsNone(broker.on_builtin_call)
        self.assertEqual((broker.count, broker.result_bytes), (3, 1024))
        self.assertIn("mcp-current", broker.notifications)
        for name in ("read_calls", "read_args", "search_calls", "search_args"):
            self.assertFalse(getattr(broker, name))

        broker.begin_turn(on_builtin_call=callback)
        self.assertEqual((broker.count, broker.result_bytes), (0, 0))
        self.assertFalse(broker.notifications)
        self.assertIs(broker.on_builtin_call, callback)
        self.assertEqual(broker.seen, {("str", "mcp-used")})
        self.assertEqual(broker.read_decisions, {"read-used": True, "read-denied": False})
        self.assertEqual(broker.search_seen, {"search-used"})
        for name, ledger in ledgers.items():
            self.assertIs(getattr(broker, name), ledger)
        self.assertTrue(broker.is_search_call({"toolCallId": "search-used"}))
        self.assertFalse(broker.is_search_call({"toolCallId": ["search-used"]}))
        broker.turn_active = True
        for ident in ("read-used", "read-denied"):
            with self.subTest(ident=ident), self.assertRaises(BuiltinDenied):
                broker.observe({"sessionUpdate": "tool_call", "toolCallId": ident,
                                "name": "read_file", "status": "pending"})
        callback.assert_not_called()

    def test_rebuild_uses_broker_threshold_with_stub_fallback(self):
        request = normalize([], "synthetic", "", None, 10000)
        for reached in (False, True):
            broker = SimpleNamespace(ledger_near_limit=Mock(return_value=reached))
            session = SimpleNamespace(client=SimpleNamespace(alive=True), broker=broker,
                                      system_hash=request.system_hash)
            reasons = classify_rebuild(session, request)
            self.assertEqual("tool_ledger_limit" in reasons, reached)
            broker.ledger_near_limit.assert_called_once_with(4000)

        for name in ("seen", "read_decisions", "search_seen"):
            with self.subTest(ledger=name):
                broker = ToolBroker(ToolSnapshot(None), Settings())
                ledger = getattr(broker, name)
                ledger.update(dict.fromkeys(range(4000)) if isinstance(ledger, dict) else range(4000))
                self.assertFalse(broker.ledger_near_limit(4001))
                self.assertTrue(broker.ledger_near_limit())
                session.broker = SimpleNamespace(**{name: ledger})
                self.assertIn("tool_ledger_limit", classify_rebuild(session, request))


class HostRegistryOwnershipTests(unittest.TestCase):
    def run_isolated(self, source):
        result = subprocess.run([sys.executable, "-S", "-c", source],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_host_helpers_import_without_astrbot_stub(self):
        self.run_isolated("""
import importlib
import sys
for name in ('host_registry', 'routing', 'host_compat'):
    importlib.import_module('agy_provider.' + name)
assert 'astrbot' not in sys.modules
assert 'agy_provider.provider' not in sys.modules
""")

    def test_host_helpers_do_not_import_provider_or_sessions(self):
        self.run_isolated("""
import importlib
import sys
from tests import astrbot_stub
for name in ('host_registry', 'routing', 'host_compat', 'monitoring', 'onboarding', 'session_admin'):
    importlib.import_module('agy_provider.' + name)
assert 'agy_provider.provider' not in sys.modules
assert 'agy_provider.sessions' not in sys.modules
from agy_provider import host_registry, onboarding, routing
assert onboarding._provider_defaults() == (host_registry.DEFAULT_CONFIG, host_registry.PROVIDER_TYPE)
assert routing.DEFAULT_CONFIG is host_registry.DEFAULT_CONFIG
assert not host_registry.is_acp_provider(object())
""")

    def test_provider_reexports_and_settings_share_registry_state(self):
        self.run_isolated("""
import importlib
import tempfile
from pathlib import Path
from unittest.mock import patch
from tests import astrbot_stub
from tests.test_tools_mode import _load_provider_module
from agy_provider import host_registry
from agy_provider.config import Settings
with tempfile.TemporaryDirectory() as root:
    with patch.dict('sys.modules', _load_provider_module(Path(root))):
        provider = importlib.import_module('agy_provider.provider')
        assert provider._instances is host_registry._instances
        for name in ('PROVIDER_TYPE', 'OWNER', 'DEFAULT_CONFIG', 'terminate_all',
                     'active_instances', 'instance_cost_snapshots', 'session_admin_instance',
                     'instance_monitor_snapshots', 'instance_turn_history_snapshots'):
            assert getattr(provider, name) is getattr(host_registry, name)
        settings = Settings(auth_bridge=False, cost_log_enabled=False)
        provider.configure(settings)
        assert provider._settings is settings is host_registry.current_settings()
        newer = Settings(auth_bridge=False, cost_log_enabled=False, enable_tools=True)
        host_registry.configure(newer)
        assert provider._settings is newer is host_registry.current_settings()
        instance = provider.AgyProvider({'id': 'synthetic', 'model': 'gemini-test'}, {})
        assert instance.settings is newer
        assert instance in provider._instances
        assert instance in host_registry.active_instances()
        assert host_registry.is_acp_provider(instance)
        import asyncio
        asyncio.run(host_registry.terminate_all())
        assert instance.runtime.stopped
""")
