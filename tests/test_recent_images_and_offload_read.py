"""近期历史图片回放与 MCP 返图的文件读取边界回归。"""

import asyncio
import base64
import importlib
import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401
from tests.fixture_env import fake_cli_controls

from agy_provider.builtin_tools import BuiltinDenied
from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.media import DeferredHistory, ImageFingerprints, prepare_media, validate_image
from agy_provider.messages import digest, normalize, prompt_blocks
from agy_provider.process import LaunchInfo, launch_args as real_launch_args
from agy_provider.sessions import Runtime, Session
from agy_provider.tools import PendingCall, ToolBroker, ToolSnapshot
from agy_provider.transport import AcpClient

FIXTURE = Path(__file__).with_name("fake_cli.py")


def _png_bytes(rgb: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw = b"\x00" + bytes(rgb)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _png_data_url(rgb: tuple[int, int, int] = (10, 20, 30)) -> str:
    return "data:image/png;base64," + base64.b64encode(_png_bytes(rgb)).decode("ascii")


def _tool(name: str = "echo"):
    return SimpleNamespace(
        active=True,
        name=name,
        description=name,
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
    )


class McpImageReadBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        settings = Settings(auth_bridge=False, enable_tools=True, enable_images=True)
        runtime = Runtime(settings, root)
        self.addAsyncCleanup(runtime.close)
        self.session = Session()
        self.enterContext(patch("agy_provider.transport.stop_process", AsyncMock()))
        self.addAsyncCleanup(self.session.close)

        self.client = AcpClient(settings)
        self.client._write = AsyncMock()
        with (
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.AcpClient", return_value=self.client),
            patch("agy_provider.transport.spawn", AsyncMock(return_value=SimpleNamespace(returncode=None))),
            patch.object(self.client, "_read", AsyncMock()),
            patch.object(self.client, "_drain_stderr", AsyncMock()),
            patch.object(self.client, "request", AsyncMock(side_effect=[
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "Antigravity ACP Server", "version": "1.5.27"},
                    "agentCapabilities": {"promptCapabilities": {"image": True}},
                },
                {"sessionId": "session"},
            ])),
            patch.object(ToolBroker, "start", AsyncMock(return_value={"name": "astrbot"})),
        ):
            await runtime.open(self.session, "system", ToolSnapshot(SimpleNamespace(tools=[_tool()])))
        self.broker = self.session.broker
        self.image = validate_image(_png_bytes(), "image/png", settings)
        self.media = self.session.home / "agy" / "brain" / "session" / ".system_generated" / "steps" / "1" / "media_0.png"
        self.media.parent.mkdir(parents=True)

    def _update(self, call):
        self.client._on_update({
            "sessionId": self.client.session_id,
            "update": {"sessionUpdate": "tool_call", **call},
        })

    async def _permission(self, call):
        await self.client._reject_request({
            "id": "permission",
            "method": "session/request_permission",
            "params": {
                "sessionId": self.client.session_id,
                "toolCall": call,
                "options": [{"optionId": "once", "kind": "allow_once"}],
            },
        })
        return self.client._write.call_args.args[0]["result"]["outcome"]

    def _read_call(self):
        path = str(self.media)
        return {
            "toolCallId": "read-1", "name": "read_file", "kind": "read", "status": "pending",
            "args": {"Path": path}, "rawInput": {"Path": path}, "locations": [{"path": path}],
        }

    def _handed_off_image_call(self):
        call = PendingCall("mcp-1", "echo", {}, asyncio.get_running_loop().create_future(), delivered=True)
        self.broker.pending[call.id] = call
        return call

    async def test_inline_delivery_grants_mcp_transit_but_keeps_media_read_denied(self):
        agents = (self.session.home / "workspace" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("You may call the session MCP tools", agents)
        self.assertIn("Do not use built-in file tools.", agents)
        self.assertNotIn(".system_generated", agents)
        self.assertIsNone(self.broker.read_workspace)

        denied = {"outcome": "cancelled"}
        read = self._read_call()
        mcp = {"toolCallId": "mcp-1", "name": "mcp_astrbot_echo", "status": "pending"}

        async def complete_prompt(method, params, timeout):
            self.assertEqual(method, "session/prompt")
            self.assertEqual(await self._permission(read), denied)
            self._update(mcp)
            self.assertEqual(await self._permission(mcp), {"outcome": "selected", "optionId": "once"})
            self.assertFalse(self.broker.pending)
            call = self._handed_off_image_call()
            self.broker.resolve(call.id, "image result", attachments=[self.image])
            self.assertEqual(call.future.result()["content"][1:], [self.image])
            self.broker.pending.pop(call.id)

            self.media.write_bytes(_png_bytes())
            with self.assertRaises(BuiltinDenied):
                self._update(read)
            self.assertEqual(await self._permission(read), denied)
            self.assertEqual(await self._permission(mcp), denied)
            return {"stopReason": "end_turn"}

        with patch.object(self.client, "request", side_effect=complete_prompt):
            self.assertEqual([event.kind async for event in self.client.generate("test")], ["done"])
        self.assertFalse(self.broker.turn_active)
        self.assertEqual(await self._permission(read), denied)
        self.assertFalse(self.broker.read_calls)
        self.assertEqual(self.broker.count, 0)

    async def test_image_delivery_ignores_offload_scan_errors(self):
        call = self._handed_off_image_call()
        with patch("agy_provider.tools.os.scandir", side_effect=OSError("synthetic")) as scan:
            self.broker.resolve(call.id, "image result", attachments=[self.image])
        scan.assert_not_called()
        self.assertEqual(call.future.result()["content"][1:], [self.image])

    async def test_closed_session_rejects_late_image_and_removes_private_media(self):
        call = self._handed_off_image_call()
        home = self.session.home
        self.media.write_bytes(_png_bytes())
        await self.session.close()
        self.assertFalse(home.exists())
        self.assertTrue(call.future.cancelled())
        with self.assertRaises(AgyError) as caught:
            self.broker.resolve(call.id, "late image", attachments=[self.image])
        self.assertEqual(caught.exception.code, "TOOL_STALE")
        self.assertEqual(await self._permission(self._read_call()), {"outcome": "cancelled"})


class RecentHistoricalImagesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(fake_cli_controls())
        self.temp = tempfile.TemporaryDirectory(prefix="agy-recent-imgs-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def test_provider_only_validates_cached_history_when_replay_uses_it(self):
        from tests.test_tools_mode import _load_provider_module

        log = self.root / "lazy.jsonl"
        url = _png_data_url()
        with (
            patch.dict(sys.modules, _load_provider_module(self.root)),
            patch.dict(os.environ, {"AGY_TEST_LOG": str(log)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
            patch("agy_provider.media.validate_image", wraps=validate_image) as check,
        ):
            sys.modules.pop("agy_provider.provider", None)
            module = importlib.import_module("agy_provider.provider")
            module.configure(Settings(auth_bridge=False, enable_images=True, history_bytes=4096))
            self.addCleanup(module.configure, Settings())
            provider = module.AgyProvider({"id": "images", "model": "gemini-test"}, {})
            self.addAsyncCleanup(provider.terminate)
            first = await provider.text_chat(prompt="photo", session_id="s", image_urls=[url])
            history = [
                {"role": "user", "content": [
                    {"type": "text", "text": "photo"}, {"type": "image_url", "image_url": {"url": url}},
                ]},
                {"role": "assistant", "content": first.completion_text},
            ]
            self.assertEqual(check.call_count, 1)
            second = await provider.text_chat(prompt="again", session_id="s", contexts=history)
            self.assertTrue(provider.runtime.telemetry.history[-1]["reused"])
            following = history + [
                {"role": "user", "content": "again"}, {"role": "assistant", "content": second.completion_text},
            ]
            await provider.text_chat(prompt="third", session_id="s", contexts=following)
            self.assertTrue(provider.runtime.telemetry.history[-1]["reused"])
            self.assertEqual(check.call_count, 1)
            # On rebuild the text budget can remove this turn before media I/O.
            await provider.text_chat(prompt="p" * 3900, session_id="s", contexts=history, system_prompt="changed")
            self.assertEqual(check.call_count, 1)
            await provider.text_chat(prompt="recall", session_id="s", contexts=history, system_prompt="new")
            self.assertEqual(check.call_count, 2)
            await provider.text_chat(prompt="photo", session_id="s", image_urls=[url])
            self.assertEqual(check.call_count, 3)  # Current input always revalidated.

        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["block_types"].count("image") for e in events if e["event"] == "prompt"],
                         [1, 0, 0, 0, 1, 1])

    async def test_unsupported_local_paths_explain_alternatives_even_without_roots(self):
        with patch("agy_provider.media.local_image_paths_supported", return_value=False):
            with self.assertRaises(AgyError) as caught:
                await prepare_media([], "x", None, [str(self.root / "test.png")], Settings(enable_images=True))
        self.assertEqual(caught.exception.code, "IMAGE_PATH")
        self.assertIn("内嵌 PNG/JPEG", caught.exception.public_message)

    async def test_current_context_image_time_does_not_consume_deferred_replay_time(self):
        from agy_provider.media import _Images

        settings = Settings(enable_images=True)
        cache, lazy = ImageFingerprints(), DeferredHistory()
        url = _png_data_url()
        await prepare_media([], "photo", None, [url], settings, cache=cache, scope="s")
        part = {"type": "image_url", "image_url": {"url": url}}
        contexts = [
            {"role": "user", "content": [part]},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": [part]},
        ]
        parts = _Images.parts
        history_loader = None

        async def simulate_slow_current(loader, value, **options):
            nonlocal history_loader
            if options.get("best_effort"):
                history_loader = loader
            elif not options.get("historical") and value:
                # The historical deadline passes while loading current input.
                history_loader.deadline = 0.0
            return await parts(loader, value, **options)

        with patch.object(_Images, "parts", simulate_slow_current):
            before, _ = await prepare_media(contexts, None, None, None, settings,
                                            cache=cache, scope="s", deferred=lazy)
        self.assertEqual(before[-1]["content"][0]["type"], "image")
        replay = await lazy.load([before[0]["content"]], 1)
        self.assertEqual(len(replay), 1)

    async def test_deferred_replay_prefers_same_inline_image_over_a_changed_file(self):
        settings = Settings(enable_images=True, image_max_count=1, media_roots=(str(self.root),))
        cache, lazy = ImageFingerprints(), DeferredHistory()
        path = str(self.root / "image.png")
        sources = [path, _png_data_url()]
        history = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": source}} for source in sources
        ]}]
        with patch("agy_provider.media._local", return_value=(_png_bytes(), (1,))) as local:
            await prepare_media([], "photo", None, sources, settings, cache=cache, scope="s")
            local.return_value = (1,)
            before, _ = await prepare_media(history, "x", None, None, settings, cache=cache, scope="s", deferred=lazy)
            parts = before[0]["content"]
            self.assertEqual(len(parts), 1)
            local.reset_mock()
            local.return_value = (_png_bytes((1, 2, 3)), (2,))
            replay = await lazy.load([parts], 1)
            local.assert_not_called()
            self.assertEqual(list(replay), [parts[0]["image_sha256"]])

    async def test_changed_file_does_not_spend_the_last_slot_for_an_identical_local_copy(self):
        settings = Settings(enable_images=True, image_max_count=1, media_roots=(str(self.root),))
        cache, lazy = ImageFingerprints(), DeferredHistory()
        paths = [str(self.root / name) for name in ("first.png", "second.png")]
        history = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": path}} for path in paths
        ]}]
        files = {path: (_png_bytes(), (idx,)) for idx, path in enumerate(paths)}

        def local(source, settings, *, metadata_only=False):
            return files[source][1] if metadata_only else files[source]

        with patch("agy_provider.media._local", side_effect=local):
            await prepare_media([], "photo", None, paths, settings, cache=cache, scope="s")
            before, _ = await prepare_media(history, "x", None, None, settings, cache=cache, scope="s", deferred=lazy)
            parts = before[0]["content"]
            files[paths[0]] = (_png_bytes((90, 80, 70)), (8,))
            replay = await lazy.load([parts], 1)
            self.assertEqual(list(replay), [parts[0]["image_sha256"]])
            self.assertEqual(lazy.loader.byte_count, len(_png_bytes()))

    async def test_deferred_local_image_requires_same_stamp_and_validated_content(self):
        settings = Settings(enable_images=True, media_roots=(str(self.root),))
        cache = ImageFingerprints()
        path = str(self.root / "image.png")
        stamp = [1]
        image = [_png_bytes()]

        def local(source, settings, *, metadata_only=False):
            return tuple(stamp) if metadata_only else (image[0], tuple(stamp))

        history = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": path}}]}]
        with patch("agy_provider.media._local", side_effect=local), patch(
            "agy_provider.media.validate_image", wraps=validate_image,
        ) as check:
            await prepare_media([], "x", None, [path], settings, cache=cache, scope="s")
            lazy = DeferredHistory()
            before, _ = await prepare_media(history, "x", None, None, settings, cache=cache, scope="s", deferred=lazy)
            self.assertEqual(check.call_count, 1)
            self.assertEqual(before[0]["content"][0]["type"], "historical_image")
            stamp[0] += 1
            image[0] = _png_bytes((90, 80, 70))
            self.assertEqual(await lazy.load([before[0]["content"]], 1), {})
            self.assertEqual(check.call_count, 2)
            stamp[0] += 1
            newer, _ = await prepare_media(history, "x", None, None, settings, cache=cache, scope="s",
                                           deferred=DeferredHistory())
            self.assertEqual(check.call_count, 3)
            self.assertEqual(newer[0]["content"][0]["type"], "image")
            await prepare_media(history, "x", None, None, settings, cache=cache, scope="other",
                                deferred=DeferredHistory())
            self.assertEqual(check.call_count, 4)

    async def test_prepare_media_window_and_tool_continuation_and_dedupe_consistency(self):
        urls = [_png_data_url((i * 40 + 10, 20, 30)) for i in range(4)]
        contexts = []
        for idx, url in enumerate(urls[:-1]):
            contexts.append({"role": "user", "content": [{"type": "text", "text": f"turn {idx}"}, {"type": "image_url", "image_url": {"url": url}}]})
            contexts.append({"role": "assistant", "content": f"reply {idx}"})

        settings_multi = Settings(enable_images=True, image_max_count=8, keep_recent_image_turns=2)
        norm, _ = await prepare_media(contexts, "follow up", None, None, settings_multi)
        user_msgs = [m for m in norm if m["role"] == "user"]
        self.assertEqual(user_msgs[0]["content"][1]["type"], "historical_image")
        self.assertEqual(user_msgs[1]["content"][1]["type"], "image")
        self.assertEqual(user_msgs[2]["content"][1]["type"], "image")

        # Same image appearing twice in a retained turn — once resolved as real image,
        # once degraded via cache/inline digest — must dedupe identically and match keep=0 hashes.
        same_png_b64 = base64.b64encode(_png_bytes((77, 88, 99))).decode("ascii")
        same_url = f"data:image/png;base64,{same_png_b64}"
        dup_ctx = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "dup check"},
                    {"type": "image_url", "image_url": {"url": same_url}},
                    {"type": "image", "mimeType": "image/jpeg", "data": same_png_b64},
                ],
            },
            {"role": "assistant", "content": "seen"},
        ]
        norm_k2, _ = await prepare_media(dup_ctx, "next", None, None, settings_multi)
        norm_k0, _ = await prepare_media(
            dup_ctx,
            "next",
            None,
            None,
            Settings(enable_images=True, image_max_count=8, keep_recent_image_turns=0),
        )
        req_k2 = normalize(norm_k2, "next", "", None, 160000, images=True)
        req_k0 = normalize(norm_k0, "next", "", None, 160000, images=True)
        self.assertEqual(req_k2.hashes, req_k0.hashes)
        self.assertEqual(len(norm_k2[0]["content"]), 2)

        # Simulated mixed real + historical fallback with identical digest dedupes to 1
        img_block = validate_image(_png_bytes((77, 88, 99)), "image/png", settings_multi)
        img_sha = digest(img_block)
        orig_recent = None
        from agy_provider import media as media_mod
        orig_recent = media_mod._Images.recent_block
        calls = {"n": 0}

        async def first_real_second_hist(self, source, declared=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return img_block
            return {"type": "historical_image", "image_sha256": img_sha}

        with patch.object(media_mod._Images, "recent_block", first_real_second_hist):
            mixed_ctx = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "mixed"},
                        {"type": "image_url", "image_url": {"url": "local-a.png"}},
                        {"type": "image_url", "image_url": {"url": "local-b.png"}},
                    ],
                },
                {"role": "assistant", "content": "seen"},
            ]
            norm_mixed, _ = await prepare_media(mixed_ctx, "next", None, None, settings_multi)
        self.assertEqual(len(norm_mixed[0]["content"]), 2)
        self.assertEqual(norm_mixed[0]["content"][1]["type"], "image")

        # Tool continuation accepts known retained image and rejects smuggled image
        call = {"id": "c-1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
        cont_ctx = [
            {"role": "user", "content": [{"type": "text", "text": "check"}, {"type": "image_url", "image_url": {"url": urls[0]}}]},
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c-1", "content": "ok"},
        ]
        norm_ok, extras_ok = await prepare_media(
            cont_ctx, None, [{"type": "image_url", "image_url": {"url": urls[0]}}], None, settings_multi
        )
        self.assertEqual(extras_ok, [])
        self.assertEqual(norm_ok[0]["content"][1]["type"], "image")
        with self.assertRaises(AgyError) as caught:
            await prepare_media(
                cont_ctx, None, [{"type": "image_url", "image_url": {"url": urls[1]}}], None, settings_multi
            )
        self.assertEqual(caught.exception.code, "INPUT")

    async def test_prepare_media_budget_short_circuit_and_timeout_isolation(self):
        from agy_provider import media as media_mod

        urls = [_png_data_url((i * 15 + 1, i * 10 + 2, 30)) for i in range(12)]
        cur_url = _png_data_url((250, 250, 250))
        contexts = [
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": u}} for u in urls],
            },
            {"role": "assistant", "content": "ok"},
        ]
        settings = Settings(enable_images=True, image_max_count=1, keep_recent_image_turns=2)

        with patch("agy_provider.media.validate_image", wraps=validate_image) as spy_validate:
            norm, extras = await prepare_media(contexts, "cur", None, [cur_url], settings)
        # At most 1 historical image decoded + 1 current image = 2 total (never decodes the remaining 11!)
        self.assertLessEqual(spy_validate.call_count, 2)
        self.assertEqual(len(extras), 1)
        self.assertEqual(sum(1 for p in norm[0]["content"] if p["type"] == "image"), 1)
        self.assertEqual(sum(1 for p in norm[0]["content"] if p["type"] == "historical_image"), 11)

        # Timeout inside historical block/metadata read never propagates to current turn
        with (
            patch.object(media_mod._Images, "_block", AsyncMock(side_effect=TimeoutError)),
            patch.object(media_mod._Images, "_historical", AsyncMock(side_effect=TimeoutError)),
        ):
            norm_to, extras_to = await prepare_media(contexts, "cur", None, None, settings)
        self.assertEqual(extras_to, [])
        self.assertTrue(all(p["type"] == "historical_image" for p in norm_to[0]["content"]))

    async def test_over_budget_history_image_does_not_consume_remaining_bytes(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        png = _png_bytes()
        large = png[:-12] + chunk(b"tEXt", b"note\x00" + b"x" * 800) + png[-12:]
        medium = png[:-12] + chunk(b"tEXt", b"note\x00" + b"x" * 180) + png[-12:]
        pngs = [large, medium, png]
        settings = Settings(enable_images=True, image_max_bytes=1024, keep_recent_image_turns=1)
        contexts = [{
            "role": "user", "content": [
                {"type": "image", "mimeType": "image/png", "data": base64.b64encode(data).decode()}
                for data in pngs
            ],
        }]
        with patch("agy_provider.media.validate_image", wraps=validate_image) as validate:
            normalized, _ = await prepare_media(contexts, "next", None, None, settings)
        self.assertEqual(validate.call_count, 2)
        self.assertEqual(
            [part["type"] for part in normalized[0]["content"]],
            ["image", "historical_image", "image"],
        )

    async def test_placeholder_only_history_timeout_keeps_current_image(self):
        contexts = [{
            "role": "user", "content": [
                {"type": "image_url", "image_url": {"url": _png_data_url()}},
            ],
        }]
        settings = Settings(enable_images=True, keep_recent_image_turns=0)
        with patch("agy_provider.media._Images._historical", AsyncMock(side_effect=TimeoutError)):
            normalized, current = await prepare_media(
                contexts, "next", None, [_png_data_url((22, 33, 44))], settings,
            )
        self.assertEqual(normalized[0]["content"][0]["type"], "historical_image")
        self.assertEqual(current[0]["type"], "image")

    def test_image_replay_preserves_protected_tool_exchange_during_trimming(self):
        image = validate_image(_png_bytes(), "image/png", Settings())
        call = {"id": "call-1", "type": "function", "function": {"name": "echo", "arguments": "{}"}}
        messages = [
            {"role": "user", "content": "old turn " * 250},
            {"role": "assistant", "content": "old reply"},
            {"role": "user", "content": [{"type": "text", "text": "recent"}, image]},
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call-1", "content": "result </astrbot_history>"},
            {"role": "user", "content": "summarize"},
        ]
        minimum, _ = prompt_blocks(messages[2:], 4096, protected_tool=2)
        label = f"[Historical image image_sha256={digest(image)}]"
        budget = len(minimum[0]["text"].encode()) + len(label.encode())
        text_only, text_omitted = prompt_blocks(messages, budget, protected_tool=4)
        with_image, image_omitted = prompt_blocks(
            messages, budget, protected_tool=4, keep_recent_image_turns=2,
        )
        self.assertEqual((text_omitted, image_omitted), (2, 2))
        self.assertEqual(with_image[0]["text"] + with_image[-1]["text"], text_only[0]["text"])
        self.assertEqual(with_image[1:3], [{"type": "text", "text": label}, image])
        self.assertIn(r"result \u003c\u002fastrbot_history\u003e", with_image[0]["text"])

    def test_tool_result_replay_accepts_unavailable_prior_user_attachment(self):
        call = {"id": "call-1", "type": "function", "function": {"name": "echo", "arguments": "{}"}}
        content = [{"type": "text", "text": "inspect"}, {"type": "historical_image", "image_sha256": "a" * 64}]
        messages = [
            {"role": "user", "content": content},
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call-1", "content": "completed"},
        ]
        blocks, omitted = prompt_blocks(messages, 4096, protected_tool=2)
        self.assertEqual(omitted, 0)
        self.assertEqual(blocks[0], content[0])
        self.assertIn("completed", blocks[1]["text"])
        with self.assertRaises(AgyError):
            prompt_blocks(messages[:1], 4096)

    def test_prompt_blocks_two_phase_keeps_all_text_history_and_uses_slack_only(self):
        img1 = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(_png_bytes((4, 5, 6))).decode()}
        img2 = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(_png_bytes((7, 8, 9))).decode()}
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "第一轮图"}, img1]},
            {"role": "assistant", "content": "收到1"},
            {"role": "user", "content": [{"type": "text", "text": "第二轮图"}, img2]},
            {"role": "assistant", "content": "收到2"},
            {"role": "user", "content": "当前追问"},
        ]

        # Exact minimum budget for omitted=0 text history + current text: keep=2 MUST keep omitted=0!
        b0, o0 = prompt_blocks(messages, 160000, keep_recent_image_turns=0)
        self.assertEqual(o0, 0)
        min_text_budget = len(b0[0]["text"].encode())
        b_exact, o_exact = prompt_blocks(messages, min_text_budget, keep_recent_image_turns=2)
        self.assertEqual(o_exact, 0)
        self.assertEqual(b_exact, b0)

        # Adding just enough slack for 1 label (newest turn img2) keeps omitted=0 and attaches img2 only
        label_len = len(f"[Historical image image_sha256={digest(img2)}]".encode())
        b_one, o_one = prompt_blocks(messages, min_text_budget + label_len + 5, keep_recent_image_turns=2)
        self.assertEqual(o_one, 0)
        self.assertEqual([b for b in b_one if b.get("type") == "image"], [img2])

        # Generous budget attaches both in chronological order
        b_both, o_both = prompt_blocks(messages, 160000, keep_recent_image_turns=2)
        self.assertEqual(o_both, 0)
        self.assertEqual([b for b in b_both if b.get("type") == "image"], [img1, img2])

    async def test_runtime_stream_rebuild_includes_retained_images_within_window(self):
        settings = Settings(
            auth_bridge=False,
            enable_images=True,
            session_reuse_mode="strict",
            keep_recent_image_turns=2,
        )
        runtime = Runtime(settings, self.root / "rt-recent")
        self.addAsyncCleanup(runtime.close)
        log_path = self.root / "cli.jsonl"
        urls = [_png_data_url((i * 50 + 10, 20, 30)) for i in range(3)]

        def fake_launch(info, home, *, customizations_mode="inherit"):
            args = real_launch_args(info, home, customizations_mode=customizations_mode)
            return [sys.executable, str(FIXTURE), "echo", *args[1:]]

        async def run_turn(req):
            async for ev in runtime.stream(req, "sess-key", "gemini-test", "default"):
                if ev.kind == "done":
                    return ev.text
            return ""

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(log_path)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", side_effect=fake_launch),
        ):
            raw1, parts1 = await prepare_media([], "看图0", None, [urls[0]], settings)
            req1 = normalize(raw1, "看图0", "sys-A", parts1, settings.history_bytes, images=True)
            ans1 = await run_turn(req1)

            hist2 = [
                {"role": "user", "content": [{"type": "text", "text": "看图0"}, {"type": "image_url", "image_url": {"url": urls[0]}}]},
                {"role": "assistant", "content": ans1},
            ]
            raw2, parts2 = await prepare_media(hist2, "追问图0", None, None, settings)
            req2 = normalize(raw2, "追问图0", "sys-B", parts2, settings.history_bytes, images=True)
            ans2 = await run_turn(req2)

            hist4 = hist2 + [
                {"role": "user", "content": "追问图0"},
                {"role": "assistant", "content": ans2},
                {"role": "user", "content": [{"type": "text", "text": "看图1"}, {"type": "image_url", "image_url": {"url": urls[1]}}]},
                {"role": "assistant", "content": "ans3"},
            ]
            raw4, parts4 = await prepare_media(hist4, "再问图1", None, None, settings)
            req4 = normalize(raw4, "再问图1", "sys-C", parts4, settings.history_bytes, images=True)
            await run_turn(req4)

        prompts = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if json.loads(line)["event"] == "prompt"]
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[0]["block_types"].count("image"), 1)
        self.assertEqual(prompts[1]["block_types"].count("image"), 1)
        self.assertEqual(prompts[2]["block_types"].count("image"), 1)
        self.assertIn("image_sha256", prompts[2]["texts"][1])


if __name__ == "__main__":
    unittest.main()
