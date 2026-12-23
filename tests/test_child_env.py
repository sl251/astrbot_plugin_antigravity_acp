"""Run the production launch paths against isolated, synthetic stdio children."""

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from agy_provider import process, quota
from agy_provider.bridge_transport import TOKEN_ENV
from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.login import LoginFlow
from agy_provider.transport import AcpClient


# Values are generated/constructed at test time and never printed by assertions.
_KEYS = ("UNRELATED_F03_CANARY", "OPENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
         TOKEN_ENV, "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "NODE_OPTIONS",
         "KUBERNETES_SERVICE_HOST")
_FAKE = r'''
import hashlib, json, os, sys
kind, marker_file, home, proxy_hash, *args = sys.argv[1:]
keys = json.loads(kind)
proxy = os.environ.get("HTTPS_PROXY", "")
leaked = [os.environ[k] for k in keys if k in os.environ]
runtime = ("PATH", "TMPDIR", "TMP", "TEMP", "USERPROFILE" if os.name == "nt" else "XDG_CONFIG_HOME")
with open(marker_file, "w", encoding="utf-8") as log:
    json.dump({"leaked": bool(leaked), "home": os.environ.get("HOME") == home,
               "runtime": all(os.environ.get(name) == home for name in runtime),
               "cert": os.environ.get("SSL_CERT_FILE") == os.path.join(home, "test-ca.pem"),
               "proxy": hashlib.sha256(proxy.encode()).hexdigest() == proxy_hash,
               "locale": os.environ.get("LANG") == "C.UTF-8",
               "dbus": "DBUS_SESSION_BUS_ADDRESS" in os.environ,
               "mac_auth": os.environ.get("__CF_USER_TEXT_ENCODING") == "0xABC:0:0",
               "args": args}, log)
echo = " ".join([proxy, *leaked])
if args == ["--version"]:
    print("1.5.25")
    print(echo, file=sys.stderr)
elif args[-1:] == ["--help"]:
    print("--gemini-dir --app-data-dir --login --include-default-customizations", echo)
elif args == ["acp", "--login"]:
    print("https://accounts.google.com/o/oauth2/auth?state=fake", echo, flush=True)
    sys.stdin.readline()
    print("sign in failed", echo, file=sys.stderr)
    sys.exit(1)
elif args == ["usage", "--json"]:
    print("Please sign in to view account usage.", echo, file=sys.stderr)
    sys.exit(1)
else:
    for line in sys.stdin:
        request = json.loads(line)
        if request.get("method") == "initialize":
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                              "result": {"protocolVersion": 1}}), flush=True)
        elif "id" in request:
            print("permission denied " + echo, file=sys.stderr, flush=True)
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": {
                "code": -32603, "message": "private fixture error " + echo}}), flush=True)
'''


class ChildEnvTests(unittest.TestCase):
    def test_case_rules_and_explicit_names(self):
        source = {"Path": "one", "PATH": "two", "http_proxy": "lower",
                  "HTTPS_PROXY": "upper", "HTTPS_PROXY_EXTRA": "excluded"}
        allowed = frozenset({"PATH", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY"})
        self.assertEqual(process._select_child_env(source, allowed, windows=True),
                         {"PATH": "two", "HTTP_PROXY": "lower", "HTTPS_PROXY": "upper"})
        self.assertEqual(process._select_child_env(source, allowed, windows=False),
                         {"PATH": "two", "http_proxy": "lower", "HTTPS_PROXY": "upper"})

    def test_proxy_policy_only_reads_environment_values_it_uses(self):
        values = {"PATH": "runtime", "SSL_CERT_DIR": "ca", "HTTPS_PROXY": "proxy",
                  "NO_PROXY": "bypass", "UNRELATED_F03_CANARY": "excluded"}
        reads = set()

        class Environment(Mapping):
            def __iter__(self):
                # TMP was removed by the host after enumeration.
                return iter((*values, "TMP"))

            def __len__(self):
                return len(values) + 1

            def __getitem__(self, key):
                if key in values:
                    reads.add(key)
                return values[key]

        with patch.object(process.os, "environ", Environment()):
            expected = {
                "inherit": {"PATH", "SSL_CERT_DIR", "HTTPS_PROXY", "NO_PROXY"},
                "direct": {"PATH", "SSL_CERT_DIR", "NO_PROXY"},
                "custom": {"PATH", "SSL_CERT_DIR"},
            }
            for mode, keys in expected.items():
                with self.subTest(mode=mode):
                    reads.clear()
                    process.build_child_env(Settings(proxy_mode=mode), purpose="probe")
                    self.assertEqual(reads, keys)


class ChildEnvLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def test_discover_discards_unrecognized_wrapper_version_output(self):
        canary = "synthetic-wrapper-private-value"
        cache = OrderedDict()

        async def capture(argv, timeout, *, env):
            return canary if argv[-1] == "--version" else "--gemini-dir --app-data-dir"

        with patch.object(process, "_DISCOVER_CACHE", cache), patch.object(process, "capture", capture):
            info = await process.discover(Settings(command=sys.executable), refresh=True)
        self.assertTrue(info.version == "unknown", "unrecognized output retained as CLI version")
        self.assertTrue(all(canary not in repr(entry) for entry in cache.values()),
                        "wrapper output retained in discovery cache")

    async def test_probe_login_session_and_quota_never_receive_host_canaries(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "home"
        home.mkdir()
        cli = root / "fake_cli.py"
        cli.write_text(_FAKE, encoding="utf-8")
        sentinels = {name: "agy-f03f04-synthetic-" + str(i) for i, name in enumerate(_KEYS)}
        proxy_secret = "synthetic-proxy-password"
        proxy = "http://fixture:" + proxy_secret + "@127.0.0.1:7890"
        proxy_hash = hashlib.sha256(proxy.encode()).hexdigest()
        # Never expose the actual workstation HOME, proxy or keyring to this fixture.
        source = {
            "HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(home),
            "SSL_CERT_FILE": str(home / "test-ca.pem"), "LANG": "C.UTF-8",
            "HTTPS_PROXY": proxy, "PATH": str(home),
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/unused-synthetic-bus",
            "__CF_USER_TEXT_ENCODING": "0xABC:0:0",
            "TEMP": str(home), "TMP": str(home), "TMPDIR": str(home),
            **sentinels,
        }
        if os.name == "nt":
            source["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        self.enterContext(patch.dict(os.environ, source, clear=True))
        self.enterContext(patch.object(process, "_DISCOVER_CACHE", OrderedDict()))
        marker_files = []
        real_spawn = process.spawn

        async def launch(argv, cwd=None, *, env=None):
            marker = root / f"child-{len(marker_files)}.json"
            marker_files.append(marker)
            self.assertTrue(all(value not in str(argv) for value in (*sentinels.values(), proxy_secret)),
                            "canary in official CLI argv")
            # macOS can synthesize a default CF encoding on launch; test the
            # plugin-supplied value, not mere presence in the child process.
            is_probe = argv[-1] in ("--version", "--help")
            expected_encoding = (
                source["__CF_USER_TEXT_ENCODING"] if sys.platform == "darwin" and not is_probe else None
            )
            self.assertEqual(env.get("__CF_USER_TEXT_ENCODING"), expected_encoding)
            return await real_spawn(
                [sys.executable, "-I", str(cli), json.dumps(_KEYS), str(marker), str(home), proxy_hash, *argv[1:]],
                cwd, env=env,
            )

        async def verify():
            return {"status": "passed"}

        for target in ("process", "login", "transport", "quota"):
            self.enterContext(patch(f"agy_provider.{target}.spawn", side_effect=launch))
        settings = Settings(command=sys.executable, startup_timeout=8)
        info = await process.discover(settings, refresh=True)
        self.assertEqual(info.version, "1.5.25")
        self.assertTrue(info.supports_login)
        self.enterContext(patch("agy_provider.login.discover", AsyncMock(
            return_value=replace(info, supports_login=None))))
        login = LoginFlow(settings, root / "login", verify)
        self.addAsyncCleanup(login.close)
        login.start("test")
        async with asyncio.timeout(8):
            while login.busy and login.state != "waiting":
                await asyncio.sleep(0.01)
        link = login.snapshot("test")
        self.assertEqual(link["url"], "https://accounts.google.com/o/oauth2/auth?state=fake")
        await login.submit("test", link["ticket"], "synthetic-one-time-code")
        await asyncio.wait_for(login.task, 8)
        self.assertEqual(login.error, "AUTH")

        client = AcpClient(settings)
        self.addAsyncCleanup(client.close)
        await client.start([sys.executable, "acp"], home)
        with self.assertRaises(AgyError) as caught:
            await client.request("fixture/fail", {}, 8)
        logger = Mock()
        logger.debug = Mock()
        logger.warning = Mock()
        service = quota.QuotaService(settings, logger=logger)
        self.addAsyncCleanup(service.close)
        result = await service.refresh(force=True)
        self.assertEqual(result["error"]["code"], "AUTH")

        calls = []
        probes = [("--version",), ("acp", "--help")]
        for path in marker_files:
            record = json.loads(path.read_text(encoding="utf-8"))
            args = tuple(record.pop("args"))
            calls.append(args)
            self.assertFalse(record["leaked"], f"canary reached child launcher: {args}")
            for key in ("home", "runtime", "cert", "proxy", "locale"):
                self.assertTrue(record[key], f"{args} omitted {key}")
            self.assertEqual(record["dbus"],
                             args not in probes and os.name == "posix" and sys.platform != "darwin")
            if args in probes:
                self.assertFalse(record["mac_auth"], "probe received the host's CF encoding")
        self.assertCountEqual(calls, [*probes, *probes, ("acp", "--login"), ("acp",), ("usage", "--json")])
        exported = repr((info, link, login.snapshot("test"), caught.exception,
                         client.stderr_diagnostics, result, service.snapshot(), logger.mock_calls))
        self.assertTrue(all(value not in exported for value in (*sentinels.values(), proxy_secret)),
                        "canary found in public failure, diagnostics, or logs")
        self.assertTrue(all(os.environ.get(key) == value for key, value in sentinels.items()),
                        "host environment changed")

