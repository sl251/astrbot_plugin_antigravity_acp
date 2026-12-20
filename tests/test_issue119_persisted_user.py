"""Provider-level regressions for wire-only projections of the current user."""

import asyncio
import base64
import copy
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401
from tests.fixture_env import fake_cli_controls
from tests.test_b07_b08_regressions import _png_data_url
from tests.test_media import _baseline_jpeg
from tests.test_tools_mode import _load_provider_module

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.media import prepare_media, prepare_persisted_user, validate_image
from agy_provider.messages import digest, normalize
from agy_provider.process import LaunchInfo


def user(content):
    return {"role": "user", "content": content}


def text(value):
    return {"type": "text", "text": value}


def image(url):
    return {"type": "image_url", "image_url": {"url": url}}


def reply(response):
    return {"role": "assistant", "content": response.completion_text}


class PersistedUserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(fake_cli_controls())
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = root / "cli.jsonl"
        self.enterContext(patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log)}))
        self.enterContext(patch.dict(sys.modules, _load_provider_module(root)))
        self.enterContext(patch("agy_provider.sessions.discover",
                                AsyncMock(return_value=LaunchInfo("fake", "1.5.29", False))))
        self.enterContext(patch("agy_provider.sessions.launch_args",
                                return_value=[sys.executable, str(Path(__file__).with_name("fake_cli.py")), "echo"]))
        sys.modules.pop("agy_provider.provider", None)
        self.module = importlib.import_module("agy_provider.provider")
        self.addCleanup(self.module.configure, Settings())

    def provider(self, **kwargs):
        self.module.configure(Settings(auth_bridge=False, enable_images=True, **kwargs))
        provider = self.module.AgyProvider({"id": "projection", "model": "gemini-test"}, {})
        self.addAsyncCleanup(provider.terminate)
        return provider

    def prompts(self):
        entries = map(json.loads, self.log.read_text(encoding="utf-8").splitlines())
        return [e for e in entries if e["event"] == "prompt"]

    async def test_caption_strip_then_host_append_and_exact_preserve_both_ledgers(self):
        provider = self.provider()
        photo = image(_png_data_url())
        original = user([text("first\n\n[图片：hidden-caption]"), text("tail"), photo])
        hint = copy.deepcopy(original)
        hint["content"].insert(0, {**text("never-save"), "_no_save": True})
        hint["content"].append({**image(_png_data_url(3)), "_no_save": True})
        before = copy.deepcopy(hint)
        current = user([text("first"), text("tail"), photo, text("temporary /compact")])
        first = await provider.text_chat(
            contexts=[current], session_id="s", agy_persisted_user=hint,
            extra_user_content_parts=[{**text("temporary /compact"), "_no_save": True}],
        )
        self.assertEqual(hint, before)
        session = next(iter(provider.runtime.sessions.values()))
        wire, _ = await prepare_media([current], None, None, None, provider.settings)
        self.assertEqual(session.sent_window.hashes[0],
                         normalize(wire, None, "", [], 160000, images=True).hashes[0])
        self.assertNotEqual(session.host_expected[0], session.sent_window.hashes[0])
        notice = {"role": "assistant", "content": "proactive"}
        history = [original, reply(first), notice]
        second = await provider.text_chat(
            contexts=history, prompt="next", session_id="s", agy_persisted_user=user("saved next"),
        )
        self.assertEqual(provider.runtime.telemetry.history[-1]["history_relation"], "host_append")
        history.extend([user("saved next"), reply(second)])
        await provider.text_chat(contexts=history, prompt="third", session_id="s")
        record = provider.runtime.telemetry.history[-1]
        self.assertTrue(record["reused"])
        self.assertEqual(record["history_relation"], "exact")
        prompts = self.prompts()
        self.assertEqual(prompts[0]["texts"], ["first", "tail", "temporary /\u200bcompact"])
        self.assertEqual(prompts[0]["block_types"].count("image"), 1)
        self.assertIn("proactive", str(prompts[1]))
        self.assertEqual(prompts[2]["texts"], ["third"])
        for private in ("hidden-caption", "never-save", "saved next"):
            self.assertNotIn(private, str(prompts))
            self.assertNotIn(private, str(provider.runtime.telemetry.safe_turn_history()))
        # Real changes to a saved caption still invalidate the native session.
        history[0]["content"][0] = text("first\n\n[图片：edited]")
        await provider.text_chat(contexts=[*history, user("third"), {"role": "assistant", "content": "reply:3"}],
                                 prompt="fourth", session_id="s")
        self.assertEqual(provider.runtime.telemetry.history[-1]["primary_reason"], "history_rewrite")

    async def test_reordered_thumbnail_eviction_and_history_identity_with_and_without_replay(self):
        # The trailer makes a raw inline digest differ from a validated image digest.
        encoded = base64.b64encode(_baseline_jpeg() + b"trailer").decode()
        original = user([
            image(_png_data_url(8)), text("original"),
            {"type": "image", "mimeType": "image/jpg", "data": encoded},
            image("data:image/jpeg;base64," + encoded),  # duplicate via another carrier
            image(_png_data_url(5)),
        ])
        original["content"][0]["image_url"]["id"] = "host-id"
        for keep in (0, 2):
            with self.subTest(keep=keep):
                provider = self.provider(keep_recent_image_turns=keep, session_reuse_mode="structured")
                self.assertEqual(provider.agy_persisted_user_version, 1)
                kwargs = dict(session_id="s", system_prompt="persona", agy_context_parts={
                    "version": 1, "source": "test", "stable_system": "persona", "transient_data": "snapshot",
                })
                responses = [item async for item in provider.text_chat_stream(
                    prompt="wire", image_urls=[_png_data_url(5), _png_data_url(1)],
                    agy_persisted_user=original, **kwargs,
                )]
                session = next(iter(provider.runtime.sessions.values()))
                self.assertEqual(session.system_hash, digest("persona"))
                self.assertEqual(len(provider.image_fingerprints.entries), 2)
                self.assertEqual(self.prompts()[-1]["block_types"].count("image"), 2)
                self.assertNotIn("original", str(self.prompts()[-1]))
                self.assertIn("snapshot", str(self.prompts()[-1]))
                first = responses[-1]
                saved_hash = session.host_expected[0]
                second = await provider.text_chat(
                    contexts=[original, reply(first)], prompt="next", **kwargs,
                )
                self.assertEqual(second.completion_text, "reply:2")
                self.assertEqual(session.host_expected[0], saved_hash)
                self.assertEqual(session.last_turn["history_relation"], "exact")
                self.assertEqual(self.prompts()[-1]["block_types"], ["text"])
                await provider.text_chat(
                    contexts=[original, reply(first), user("next"), reply(second)], prompt="third", **kwargs,
                )
                self.assertTrue(session.last_turn["reused"])
                await provider.terminate()

    async def test_evicted_remote_images_never_fetch_and_cached_identity_is_scoped(self):
        provider = self.provider()
        url = "https://example.invalid/original"
        with patch("agy_provider.media._download", return_value=(_baseline_jpeg(), "image/jpeg")) as download:
            # Prime one session through a genuine current attachment.
            first = await provider.text_chat(session_id="cached", prompt="first", image_urls=[url])
            download.assert_awaited_once()
        entries = provider.image_fingerprints.entries.copy()
        hashes = []
        with (
            patch("agy_provider.media._resolve") as resolve,
            patch("agy_provider.media._download") as download,
            patch("agy_provider.media._local") as local,
        ):
            for sid, prior in (("cached", [user([text("first"), image(url)]), reply(first)]), ("other", [])):
                original = user([image(url), image("http://127.0.0.1/private")])
                answer = await provider.text_chat(
                    session_id=sid, contexts=prior, prompt="no images", agy_persisted_user=original,
                )
                hashes.append(provider.runtime.sessions[digest([sid, None])].host_expected[-2])
                self.assertEqual(self.prompts()[-1]["block_types"], ["text"])
                await provider.text_chat(
                    session_id=sid, contexts=[*prior, original, reply(answer)], prompt="next",
                )
                self.assertTrue(provider.runtime.telemetry.history[-1]["reused"])
            self.assertNotEqual(*hashes)
            resolve.assert_not_called()
            download.assert_not_called()
            local.assert_not_called()
        self.assertEqual(provider.image_fingerprints.entries, entries)

    async def test_uncached_inline_history_without_replay_skips_validation_and_reuses(self):
        provider = self.provider(keep_recent_image_turns=0)
        encoded = base64.b64encode(_baseline_jpeg() + b"trailer").decode()
        original = user([image(_png_data_url()), {"type": "image", "mimeType": "image/jpg", "data": encoded}])
        with patch("agy_provider.media.validate_image", wraps=validate_image) as validate:
            first = await provider.text_chat(session_id="s", prompt="wire", agy_persisted_user=original)
            await provider.text_chat(session_id="s", contexts=[original, reply(first)], prompt="next")
            validate.assert_not_called()
        record = provider.runtime.telemetry.history[-1]
        self.assertTrue(record["reused"])
        self.assertEqual(record["history_relation"], "exact")
        self.assertFalse(provider.image_fingerprints.entries)
        self.assertEqual([p["block_types"] for p in self.prompts()], [["text"], ["text"]])

    async def test_disabled_replay_matches_damaged_history_only_as_bounded_placeholders(self):
        provider = self.provider(keep_recent_image_turns=0, image_max_bytes=1024)
        settings, cache = provider.settings, provider.image_fingerprints
        # Invalid prefix, unknown signature, and invalid data after a valid PNG prefix.
        for encoded in ("!!!!", "AAAA", "iVBORw0KGgoA!!!!"):
            with self.subTest(encoded=encoded):
                original = user([image("data:image/png;base64," + encoded)])
                saved = await prepare_persisted_user(original, settings, cache, "s")
                history, _ = await prepare_media([original], "next", None, None, settings, cache=cache, scope="s")
                self.assertEqual(saved, history[0]["content"])
                self.assertEqual(saved[0]["type"], "historical_image")
                with self.assertRaises(AgyError):
                    await prepare_media([original], None, None, None, settings)
        for length in (1368, 2048):
            block = {"type": "image", "mimeType": "image/png", "data": "A" * length}
            self.assertIsNone(await prepare_persisted_user(user([block]), settings, cache, "s"))
        self.assertFalse(cache.entries)

    async def test_cached_canonical_image_wins_even_without_recent_replay(self):
        provider = self.provider(keep_recent_image_turns=0)
        encoded = base64.b64encode(_baseline_jpeg() + b"removed").decode()
        url = "data:image/jpeg;base64," + encoded
        original = user([text("caption"), image(url)])
        with patch("agy_provider.media.validate_image", wraps=validate_image) as validate:
            answer = await provider.text_chat(
                session_id="s", prompt="wire", image_urls=[url], agy_persisted_user=original,
            )
            await provider.text_chat(session_id="s", contexts=[original, reply(answer)], prompt="next")
            self.assertEqual(validate.call_count, 1)
        self.assertTrue(provider.runtime.telemetry.history[-1]["reused"])

    async def test_timeout_drops_entire_hint_and_keeps_wire_image_budget(self):
        provider = self.provider(image_max_count=1)
        wire = user([text("wire"), image(_png_data_url())])
        saved = user([text("saved"), image(_png_data_url(4))])
        with patch("agy_provider.media.validate_image", side_effect=[
            validate_image(base64.b64decode(wire["content"][1]["image_url"]["url"].split(",")[1]),
                           "image/png", provider.settings),
            TimeoutError(),
        ]) as validate:
            answer = await provider.text_chat(session_id="s", contexts=[wire], agy_persisted_user=saved)
            self.assertEqual(validate.call_count, 2)
        await provider.text_chat(session_id="s", contexts=[wire, reply(answer)], prompt="next")
        self.assertTrue(provider.runtime.telemetry.history[-1]["reused"])
        self.assertEqual(len(provider.image_fingerprints.entries), 1)

    async def test_invalid_hint_falls_back_to_temporary_extras_without_io(self):
        provider = self.provider(history_bytes=4096, image_max_count=2, image_max_bytes=1024)
        invalid = [
            None, "raw-hash", {}, {"role": "system", "content": "private"},
            {**user("private"), "tool_calls": []}, user("  "), user([]),
            user([text("x")] * 129), user([text("界" * 1366)]), user("\ud800"),
            user([{"type": "historical_image", "image_sha256": "a" * 64}]),
            user([{**text("private"), "_no_save": 1}]), user([{"type": "text", "text": []}]),
            user([{**text("private"), "_no_save": True}]), user([image("/local/file")]),
            user([image("file:///local/file")]), user([image("https://example.invalid/" + "x" * 8192)]),
            user([image(_png_data_url())] * 3), user([image("data:image/png;base64," + "A" * 1400)]),
            user([image("data:image/png;base64,AAAA")]), user([image("data:image/png;base64,!!!!")]),
            user([{"type": "image", "mimeType": "image/svg+xml", "data": "AAAA"}]),
        ]
        cycle = []
        cycle.append(cycle)
        invalid.append(user(cycle))
        with (
            patch("agy_provider.media._local") as local,
            patch("agy_provider.media._download") as download,
            patch("agy_provider.media._resolve") as resolve,
        ):
            history = []
            for hint in invalid:
                response = await provider.text_chat(
                    session_id="s", contexts=[*history, user([text("kept"), text("extra")])],
                    extra_user_content_parts=[{**text("extra"), "_no_save": True}],
                    agy_persisted_user=hint,
                )
                session = next(iter(provider.runtime.sessions.values()))
                self.assertEqual(session.host_expected[-2], digest(user("kept")))
                self.assertEqual(self.prompts()[-1]["texts"], ["keptextra"])
                if history:
                    self.assertTrue(session.last_turn["reused"])
                history.extend([user("kept"), reply(response)])
            local.assert_not_called()
            download.assert_not_called()
            resolve.assert_not_called()
        self.assertFalse(provider.image_fingerprints.entries)

    async def test_missing_hint_keeps_rewrite_and_cannot_override_current_validation(self):
        provider = self.provider()
        original = user([image(_png_data_url()), text("[图片：original]")])
        first = await provider.text_chat(prompt="wire", session_id="s")
        await provider.text_chat(contexts=[original, reply(first)], prompt="next", session_id="s")
        self.assertEqual(provider.runtime.telemetry.history[-1]["primary_reason"], "history_rewrite")
        with self.assertRaises(AgyError):
            await provider.text_chat(session_id="s", prompt="", agy_persisted_user=original)
        with self.assertRaises(AgyError):
            await provider.text_chat(session_id="s", prompt="invalid", image_urls=["data:image/png;base64,AAAA"],
                                     agy_persisted_user=original)
        self.assertEqual(len(self.prompts()), 2)

    async def test_cancellation_during_hint_verification_never_starts_prompt(self):
        provider = self.provider()
        signal = asyncio.Event()

        async def cancel(*args, **kwargs):
            signal.set()
            await asyncio.Event().wait()

        with patch("agy_provider.media._worker", side_effect=cancel), self.assertRaises(asyncio.CancelledError):
            await provider.text_chat(prompt="wire", session_id="s", abort_signal=signal,
                                     agy_persisted_user=user([image(_png_data_url())]))
        self.assertFalse(provider.runtime.sessions)
        self.assertFalse(provider.image_fingerprints.entries)
