import asyncio
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401
from tests.fixture_env import fake_cli_controls

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.messages import prompt_blocks
from agy_provider.models import catalog_names, select, split_model_effort
from agy_provider.probe import probe
from agy_provider.process import LaunchInfo, discover
from agy_provider.transport import AcpClient

FIXTURE = Path(__file__).with_name("fake_cli.py")


class AcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agy test with spaces ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def run_probe(self, scenario="probe", **kwargs):
        settings = Settings(
            auth_bridge=False, startup_timeout=0.2 if scenario == "hang" else 5
        )
        with (
            patch(
                "agy_provider.probe.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False)),
            ),
            patch(
                "agy_provider.probe.launch_args",
                return_value=[sys.executable, str(FIXTURE), scenario],
            ),
        ):
            result = await probe(settings, root=self.root, details=True, **kwargs)
        self.assertEqual(list(self.root.iterdir()), [])
        return result

    async def test_probe_real_child_handshake_no_generation(self):
        result = await self.run_probe()
        self.assertEqual(result["status"], "passed")
        self.assertFalse(result["model_prompt_sent"])
        self.assertEqual(result["model_count"], 2)
        self.assertEqual(result["efforts"], ["low", "high"])
        self.assertEqual(result["verified_checks"], {"initialize": True, "session_new": True})
        self.assertNotIn("must-not-publish", str(result))

    async def test_model_switch_uses_new_efforts(self):
        result = await self.run_probe(model="opaque-id", effort="medium")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["efforts"], ["medium"])
        self.assertEqual(result["selected_model"], "opaque-id")
        self.assertTrue(result["verified_checks"]["model_selection"])

    def test_split_model_effort_only_removes_one_exact_suffix(self):
        for model, expected in (
            ("gemini-3.8-flash-low", ("gemini-3.8-flash", "low")),
            ("gemini-4-hydrogen-medium", ("gemini-4-hydrogen", "medium")),
            ("gemini-4-hydrogen-high-low", ("gemini-4-hydrogen-high", "low")),
            ("models/gemini-4-hydrogen-xhigh", ("models/gemini-4-hydrogen", "xhigh")),
            *((model, (model, None)) for model in (
                "gemini-flash-lite", "gemini-preview-03-25", "gemini-default",
                "gemini-HIGH", "high", "-high", "models/-high",
            )),
        ):
            with self.subTest(model=model):
                self.assertEqual(split_model_effort(model), expected)

    async def test_variant_catalog_switches_base_then_xhigh(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory, "rpc.jsonl")
            with fake_cli_controls(), patch.dict(os.environ, {"AGY_TEST_LOG": str(log)}):
                report = await self.run_probe("variant-catalog", model="gemini-4-hydrogen-xhigh",
                                              fallback_effort="low")
            calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(report["status"], "passed")
        self.assertFalse(report["model_prompt_sent"])
        self.assertEqual(report["selected_model"], "gemini-4-hydrogen")
        self.assertEqual(report["resolved_model"], "gemini-4-hydrogen")
        self.assertEqual(report["resolved_effort"], "xhigh")
        self.assertTrue(report["verified_checks"]["model_selection"])
        self.assertEqual(report["efforts"], ["low", "medium", "high", "xhigh"])
        self.assertIn({"id": "gemini-4-hydrogen-xhigh", "name": "gemini-4-hydrogen-xhigh",
                       "base_model": "gemini-4-hydrogen", "effort": "xhigh"}, report["models"])
        self.assertEqual([(r["option"], r["value"]) for r in calls if r["event"] == "config"], [
            ("model", "gemini-4-hydrogen"), ("thought_level", "xhigh"),
        ])
        self.assertFalse(any(r["event"] == "prompt" for r in calls))

    async def test_variant_effort_must_be_supported_and_cannot_conflict_in_probe(self):
        for model, effort, code in (
            ("gemini-3.8-flash", "xhigh", "UNSUPPORTED"),
            ("gemini-3.8-flash-xhigh", "default", "UNSUPPORTED"),
            ("gemini-4-hydrogen-high", "low", "CONFIG"),
        ):
            with self.subTest(model=model, effort=effort):
                report = await self.run_probe("variant-catalog", model=model, effort=effort)
                self.assertEqual((report["status"], report["error_code"]), ("blocked", code))

    async def test_exact_selector_id_and_legacy_variant_are_preserved(self):
        model = "gemini-native-high"
        client = AcpClient(Settings())
        client.set_option = AsyncMock(return_value={"configOptions": [{"id": "model", "currentValue": model}]})
        client.request = AsyncMock(return_value={"models": {"currentModelId": model}})
        modern = {"configOptions": [{"id": "model", "options": [
            {"value": "gemini-native"}, {"value": model},
        ]}]}
        await select(client, modern, model, "default")
        client.set_option.assert_awaited_once_with("model", model)
        self.assertEqual(client.model_selection.effective_effort, "default")
        legacy = {"models": {"availableModels": [{"modelId": model}]}}
        await select(client, legacy, model, "default")
        client.request.assert_awaited_once_with(
            "session/set_model", {"sessionId": client.session_id, "modelId": model}, client.settings.startup_timeout,
        )
        self.assertEqual(client.confirmed_model, model)

    async def test_variant_runtime_prefers_explicit_effort_and_checks_model_receipt(self):
        client = AcpClient(Settings())
        model = "gemini-hydrogen"
        result = {"configOptions": [
            {"id": "model", "currentValue": model, "options": [{"value": model}]},
            {"id": "thought_level", "currentValue": "medium", "options": [{"value": "low"}, {"value": "high"}]},
        ]}
        receipt = {"configOptions": [{"id": "model", "currentValue": model},
                                     {"id": "thought_level", "currentValue": "low"}]}
        client.set_option = AsyncMock(return_value=receipt)
        with patch("astrbot.api.logger") as logger:
            await select(client, result, model + "-high", "low")
        client.set_option.assert_awaited_once_with("thought_level", "low")
        logger.warning.assert_called_once()
        self.assertNotIn(model, str(logger.warning.call_args))
        self.assertEqual(client.confirmed_model, model)
        receipt["configOptions"][0]["currentValue"] = model + "-high"
        with self.assertRaises(AgyError) as caught:
            await select(client, result, model + "-low", "default")
        self.assertEqual(caught.exception.code, "MODEL")
        self.assertIsNone(client.confirmed_model)
        self.assertIsNone(client.model_selection)

    async def test_unsupported_effort_never_passes(self):
        result = await self.run_probe(model="opaque-id", effort="high")
        self.assertEqual(
            (result["status"], result["error_code"]), ("blocked", "UNSUPPORTED")
        )

    async def test_removed_model_never_passes(self):
        result = await self.run_probe(model="removed-model")
        self.assertEqual(result["error_code"], "MODEL")

    async def test_auth_failure_redacted(self):
        result = await self.run_probe("auth")
        self.assertEqual(result["error_code"], "AUTH")
        self.assertNotIn("FAKE-PRIVATE", str(result))

    async def test_refresh_tls_failure_and_oauth_rejection_are_distinct(self):
        for scenario, expected in (("refresh-tls", "TLS"), ("refresh-denied", "AUTH")):
            with self.subTest(scenario=scenario):
                result = await self.run_probe(scenario)
                self.assertEqual(
                    (result["status"], result["stage"], result["error_code"]),
                    ("blocked", "session/new", expected),
                )
                self.assertFalse(result["model_prompt_sent"])
                self.assertNotIn("FAKE-PRIVATE", str(result))
                self.assertNotIn("/private/test", str(result))

    async def test_startup_exit_reports_phase_and_exit_code_without_raw_output(self):
        result = await self.run_probe("startup-exit")
        self.assertEqual(
            (result["error_code"], result["stage"], result["exit_code"]),
            ("STARTUP_EXIT", "initialize", 23),
        )
        self.assertNotIn("FAKE-PRIVATE", str(result))
        self.assertNotIn("/private/test", str(result))

    async def test_zero_exit_before_handshake_is_still_startup_failure(self):
        result = await self.run_probe("startup-zero")
        self.assertEqual(
            (result["error_code"], result["exit_code"]), ("STARTUP_EXIT", 0)
        )

    async def test_legacy_wrapper_refusal_is_classified_across_stderr_chunks(self):
        result = await self.run_probe("wrapper-exit")
        self.assertEqual(
            (result["error_code"], result["exit_code"]), ("CLI_WRAPPER", 23)
        )
        self.assertNotIn("FAKE-PRIVATE", str(result))

    async def test_known_network_evidence_takes_precedence_over_startup_exit(self):
        result = await self.run_probe("network-exit")
        self.assertEqual((result["error_code"], result["exit_code"]), ("NETWORK", 23))

    async def test_success_is_not_vetoed_by_stderr_warning(self):
        result = await self.run_probe("wrapper-warning")
        self.assertEqual(result["status"], "passed")
        self.assertNotIn("error_code", result)

    async def test_explicit_auth_error_is_not_overridden_by_wrapper_stderr(self):
        result = await self.run_probe("auth-with-wrapper-warning")
        self.assertEqual(result["error_code"], "AUTH")

    async def test_exit_after_handshake_is_transport_failure(self):
        result = await self.run_probe("post-init-exit")
        self.assertEqual(
            (result["error_code"], result["stage"], result["exit_code"]),
            ("TRANSPORT", "session/new", 23),
        )

    async def test_explicit_missing_command_does_not_fall_back_or_echo_path(self):
        missing = str(self.root / "private-location" / "missing-agy")
        with patch("agy_provider.process.shutil.which") as which:
            with self.assertRaises(AgyError) as caught:
                await discover(Settings(command=missing))
        self.assertEqual(caught.exception.code, "COMMAND_NOT_FOUND")
        self.assertNotIn(missing, str(caught.exception))
        which.assert_not_called()

    async def test_empty_model_catalog(self):
        result = await self.run_probe("no-models")
        self.assertEqual(result["error_code"], "NO_MODELS")

    async def test_timeout_reaps_actual_child(self):
        result = await self.run_probe("hang")
        self.assertEqual(result["error_code"], "TIMEOUT")

    async def test_text_and_thought_over_real_stdio(self):
        client = AcpClient(
            Settings(auth_bridge=False, startup_timeout=5, request_timeout=5)
        )
        self.addAsyncCleanup(client.close)
        await client.start([sys.executable, str(FIXTURE), "generate"], self.root)
        await client.new_session(self.root)
        events = [event async for event in client.generate("offline fixture only")]
        self.assertEqual([event.kind for event in events], ["thought", "text", "done"])
        self.assertEqual(events[1].text, "fake answer")
        proc = client.proc
        await client.close()
        self.assertIsNotNone(proc.returncode)

    async def test_large_replay_fits_budget_and_crosses_stdio_intact(self):
        settings = Settings.from_dict({"history_bytes": 180224, "auth_bridge": False})
        history = [
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "obsolete " * (settings.history_bytes // 6)},
            {"role": "user", "content": "recent question"},
            {"role": "assistant", "content": '最新<内容/> "quoted"\n' * (settings.history_bytes // 48)},
        ]
        current = {"role": "user", "content": "current question"}
        blocks, omitted = prompt_blocks([*history, current], settings.history_bytes)
        self.assertEqual(omitted, 2)
        packed = blocks[0]["text"]
        self.assertGreater(len(packed.encode()), settings.history_bytes * 3 // 4)
        self.assertLessEqual(len(packed.encode()), settings.history_bytes)
        self.assertTrue(packed.endswith("\n\ncurrent question"))
        body = packed.split("\n</astrbot_history>\n", 1)[0].split("\n", 1)[1]
        self.assertEqual(json.loads(body), {"omitted_messages": 2, "messages": history[2:]})

        client = AcpClient(settings)
        self.addAsyncCleanup(client.close)
        log = self.root / "cli.jsonl"
        with fake_cli_controls(), patch.dict(os.environ, {"AGY_TEST_LOG": str(log)}):
            await client.start([sys.executable, str(FIXTURE), "generate"], self.root)
            await client.new_session(self.root)
            events = [event async for event in client.generate(blocks)]
        self.assertEqual([event.kind for event in events], ["thought", "text", "done"])
        prompts = [row for line in log.read_text(encoding="utf-8").splitlines()
                   if (row := json.loads(line))["event"] == "prompt"]
        self.assertEqual(len(prompts), 1)
        self.assertTrue(prompts[0]["texts"] == [packed])

    async def test_available_commands_before_session_reply_and_idle_refresh(self):
        client = AcpClient(Settings(auth_bridge=False, startup_timeout=5))
        self.addAsyncCleanup(client.close)
        await client.start([sys.executable, str(FIXTURE), "slash-commands"], self.root)
        await client.new_session(self.root)

        self.assertFalse(client.active)
        self.assertEqual(client.available_commands, frozenset({"review.topic"}))
        self.assertEqual(client._pending_commands, {})

        await client.set_option("thought_level", "high")
        self.assertFalse(client.active)
        self.assertEqual(client.available_commands, frozenset({"custom:refresh"}))
        self.assertEqual(client._pending_commands, {})
        self.assertTrue(client.events.empty())

    async def test_available_commands_validate_and_cap_entries_and_pending_sessions(self):
        client = AcpClient(Settings())

        def advertise(sid, entries):
            client._on_update({"sessionId": sid, "update": {
                "sessionUpdate": "available_commands_update", "availableCommands": entries,
            }})

        for i in range(5):
            advertise(f"session-{i}", [{"name": f"command-{i}"}])
        self.assertEqual(set(client._pending_commands), {f"session-{i}" for i in range(1, 5)})
        self.assertEqual(client.available_commands, frozenset())

        client.session_id = "current"
        valid = [" /Review.Topic ", "//TEAM:PLAN", "review.topic", "x" * 64]
        invalid = ["", "/", ".plan", "a/b", "x" * 65, "中", "do stuff", "x\nplan", None, 1]
        entries = [{"name": name} for name in valid + invalid] + ["broken", {}]
        entries += [{"name": "filler"}] * (256 - len(entries))
        advertise("current", [*entries, {"name": "over-limit"}])
        expected = frozenset({"review.topic", "team:plan", "x" * 64, "filler"})
        self.assertEqual(client.available_commands, expected)
        advertise("current", {"name": "not-a-list"})
        self.assertEqual(client.available_commands, expected)
        client.active = True
        advertise("other", [{"name": "other-command"}])
        self.assertEqual(client.available_commands, expected)
        advertise("current", [])
        self.assertEqual(client.available_commands, frozenset())

    async def test_missing_cli(self):
        with (
            patch.dict(os.environ, {"PATH": str(self.root), "LOCALAPPDATA": str(self.root)}),
            patch("agy_provider.process.shutil.which", return_value=None),
            patch.object(Path, "home", return_value=self.root),
        ):
            with self.assertRaises(AgyError) as caught:
                await discover(Settings())
        self.assertEqual(caught.exception.code, "NOT_INSTALLED")

    async def test_cmd_and_bat_rejected(self):
        for suffix in (".cmd", ".bat"):
            path = self.root / ("agy" + suffix)
            path.touch()
            with self.assertRaises(AgyError) as caught:
                await discover(Settings(command=str(path)))
            self.assertEqual(caught.exception.code, "CONFIG")

    @unittest.skipUnless(os.name == "nt", "Windows default installation path")
    async def test_windows_default_native_executable_with_spaces(self):
        binary = self.root / "agy" / "bin" / "agy.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        capture = AsyncMock(
            side_effect=["agy 1.5.19", "--gemini-dir --app-data-dir"]
        )
        with (
            patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}),
            patch("agy_provider.process.shutil.which", return_value=None),
            patch("agy_provider.process.capture", capture),
        ):
            info = await discover(Settings())
        self.assertEqual(info.binary, str(binary))
        self.assertEqual(capture.call_args_list[0].args[0], [str(binary), "--version"])

    async def test_spawn_uses_hidden_window_on_windows(self):
        from agy_provider.process import spawn

        with patch(
            "agy_provider.process.asyncio.create_subprocess_exec",
            AsyncMock(return_value=SimpleNamespace(pid=999999)),
        ) as create, patch("agy_provider.process.WindowsJob.attach", return_value=None):
            await spawn(["fake-agy", "acp"], self.root)
        kwargs = create.call_args.kwargs
        self.assertEqual(
            kwargs.get("creationflags"), 0x08000000 if os.name == "nt" else None
        )
        self.assertEqual(kwargs["start_new_session"], os.name == "posix")

    async def test_legacy_switch_does_not_reuse_old_efforts(self):
        result = {
            "models": {
                "currentModelId": "gemini-a",
                "availableModels": [{"modelId": "gemini-a"}, {"modelId": "gemini-b"}],
            },
            "configOptions": [{"id": "thought_level", "options": [{"value": "high"}]}],
        }
        client = AcpClient(Settings())
        client.request = AsyncMock(return_value={})
        with self.assertRaises(AgyError) as caught:
            await select(client, result, "gemini-b", "high")
        self.assertEqual(caught.exception.code, "UNSUPPORTED")

    def test_grouped_catalog_filters_non_gemini(self):
        result = {
            "configOptions": [
                {
                    "id": "model",
                    "options": [
                        {
                            "name": "group",
                            "options": [
                                {"value": "opaque", "name": "Gemini"},
                                {"value": "other", "name": "Other"},
                            ],
                        }
                    ],
                }
            ]
        }
        self.assertEqual(catalog_names(result), {"opaque": "Gemini"})

    async def test_discover_caches_by_file_stat_and_populates_login_support(self):
        binary = self.root / ("agy.exe" if os.name == "nt" else "agy")
        binary.write_bytes(b"binary-v1")
        if os.name == "posix":
            binary.chmod(0o755)
        mock_capture = AsyncMock(
            side_effect=[
                "agy 1.5.9",
                "--gemini-dir --app-data-dir --agent --login",
                "agy 1.6.0",
                "--gemini-dir --app-data-dir --agent",
            ]
        )
        settings = Settings(command=str(binary))
        with patch("agy_provider.process.capture", mock_capture):
            first = await discover(settings)
            second = await discover(settings)
            self.assertEqual(first, second)
            self.assertTrue(first.supports_login)
            # 第二次相同 stat 命中进程内缓存，不额外启动子进程
            self.assertEqual(mock_capture.await_count, 2)
            # 文件体积变化后缓存自动失效重测
            binary.write_bytes(b"binary-v2-updated")
            third = await discover(settings)
            self.assertEqual(third.version, "agy 1.6.0")
            self.assertFalse(third.supports_login)
            self.assertEqual(mock_capture.await_count, 4)

    async def test_discover_accepts_help_without_agent_flag(self):
        binary = self.root / ("agy.exe" if os.name == "nt" else "agy")
        binary.write_bytes(b"binary-no-agent")
        if os.name == "posix":
            binary.chmod(0o755)
        mock_capture = AsyncMock(
            side_effect=[
                "agy 1.5.19",
                "--gemini-dir --app-data-dir --include-default-customizations --disable-telemetry --login",
            ]
        )
        with patch("agy_provider.process.capture", mock_capture):
            info = await discover(Settings(command=str(binary)))
        self.assertEqual(info.version, "agy 1.5.19")
        self.assertTrue(info.include_default_customizations)
        self.assertTrue(info.disable_telemetry)
        self.assertTrue(info.supports_login)
        self.assertEqual(mock_capture.await_count, 2)

    async def test_discover_rejects_mixed_metadata_if_binary_changes_during_detection(self):
        binary = self.root / ("agy.exe" if os.name == "nt" else "agy")
        binary.write_bytes(b"old")
        if os.name == "posix":
            binary.chmod(0o755)
        version_read = asyncio.Event()

        async def capture_version_and_help(args, *_, **kwargs):
            if args[1:] == ["--version"]:
                version = "1.5.18" if binary.read_bytes() == b"old" else "1.5.21"
                version_read.set()
                return version
            await version_read.wait()
            if binary.read_bytes() == b"old":
                binary.write_bytes(b"new binary")
            return "--gemini-dir --app-data-dir --login"

        with patch("agy_provider.process.capture", side_effect=capture_version_and_help) as capture:
            result = await discover(Settings(command=str(binary)))
            self.assertEqual(result.version, "1.5.21")
            self.assertTrue(result.supports_login)
            self.assertEqual(capture.await_count, 4)
            self.assertIs(await discover(Settings(command=str(binary))), result)
            self.assertEqual(capture.await_count, 4)

    async def test_probe_discards_replaced_cli_evidence_but_propagates_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                identity = ("original",)
                entered = asyncio.Event()
                resume = asyncio.Event()

                async def session_new(*args):
                    entered.set()
                    await resume.wait()
                    return {}

                client = SimpleNamespace(
                    start=AsyncMock(), close=AsyncMock(), new_session=session_new,
                    proc=None, capabilities={}, verified_read=True,
                    _diagnose=lambda error: error,
                )
                progress = []
                with (
                    patch("agy_provider.probe.configured_binary_identity", return_value=identity) as current,
                    patch("agy_provider.probe.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.18", False, identity=identity))),
                    patch("agy_provider.probe.AcpClient", return_value=client),
                ):
                    task = asyncio.create_task(probe(Settings(auth_bridge=False), root=self.root, progress=progress.append))
                    await asyncio.wait_for(entered.wait(), 5)
                    current.return_value = ("replacement",)
                    if cancel:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        resume.set()
                        report = await task
                        self.assertEqual(report["error_code"], "CLI_CHANGED")
                        self.assertEqual(report["verified_checks"], {})
                        self.assertNotIn("verified_read", report)
                        self.assertNotIn("cli_version", report)
                        handshake = next(row for row in progress if row["stage"] == "session/new")
                        self.assertEqual(handshake["verified_checks"], {"initialize": True})
                client.close.assert_awaited_once()
                self.assertEqual(list(self.root.iterdir()), [])

    async def test_probe_minimal_passes_flag_and_blocks_unsupported_cli(self):
        from agy_provider.process import launch_args as real_launch_args

        seen_args = []

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            seen_args.append(args)
            return [sys.executable, str(FIXTURE), "probe", *args[1:]]

        minimal_settings = Settings(
            auth_bridge=False, startup_timeout=5, agy_customizations_mode="minimal"
        )
        with (
            patch(
                "agy_provider.probe.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.19", False, True)),
            ),
            patch("agy_provider.probe.launch_args", side_effect=fake_launch),
        ):
            supported = await probe(minimal_settings, root=self.root, details=True)
        self.assertEqual(supported["status"], "passed")
        self.assertEqual(supported["minimal_tools_status"], "flag_available_unverified")
        self.assertEqual(len(seen_args), 1)
        self.assertIn("--include-default-customizations=false", seen_args[0])
        self.assertNotIn("--agent", seen_args[0])

        with patch(
            "agy_provider.probe.discover",
            AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.2", False, False)),
        ):
            unsupported = await probe(minimal_settings, root=self.root, details=True)
        self.assertEqual(unsupported["status"], "blocked")
        self.assertEqual(unsupported["stage"], "initialize")
        self.assertEqual(unsupported["error_code"], "UNSUPPORTED")
        self.assertEqual(unsupported["minimal_tools_status"], "unsupported")
        self.assertEqual(list(self.root.iterdir()), [])
