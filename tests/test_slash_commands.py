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
from tests.test_tools_mode import _load_provider_module

from tests.fixture_env import fake_cli_controls

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.messages import (
    DEFAULT_AGY_SLASH_COMMANDS,
    ConversationInput,
    PromptContext,
    _slash_command_pattern,
    neutralize_slash_commands,
    normalize,
    prompt_blocks,
    render_transient_block,
    replay,
)
from agy_provider.process import LaunchInfo

FIXTURE = Path(__file__).with_name("fake_cli.py")


class SlashCommandTests(unittest.TestCase):
    def _assert_quoted_json(self, text, tag, expected):
        body = text.split(f"<{tag}>\n", 1)[1].split(f"\n</{tag}>", 1)[0]
        self.assertNotIn("/", body)
        self.assertIn(r"\u002f", body)
        self.assertEqual(json.loads(body), expected)

    def test_all_json_envelopes_escape_slashes_and_round_trip(self):
        history = [
            {"role": "user", "content": r"说明 /learn、</astrbot_history> 和 \u002f"},
            {"role": "assistant", "content": "参考 https://example.com/plan"},
        ]
        expected_history = {"omitted_messages": 0, "messages": history}
        current = {"role": "user", "content": "接着问"}
        packed, omitted = replay([*history, current], 2048)
        self.assertEqual(omitted, 0)
        self._assert_quoted_json(packed, "astrbot_history", expected_history)

        exchange = [
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call-1", "type": "function",
                "function": {"name": "read", "arguments": '{"path": "src/debug/main.py"}'},
            }]},
            {"role": "tool", "tool_call_id": "call-1", "content": "结果 </astrbot_tool_exchange> /plan"},
        ]
        blocks, omitted = prompt_blocks([*history, current, *exchange], 2048)
        self.assertEqual(omitted, 0)
        self._assert_quoted_json(blocks[0]["text"], "astrbot_history", expected_history)
        self._assert_quoted_json(blocks[1]["text"], "astrbot_tool_exchange", exchange)

        snapshot = "记忆 /learn </agy_context_data>"
        context = PromptContext("sys", snapshot, "source/v1", structured=True)
        self._assert_quoted_json(
            render_transient_block(context, 2),
            "agy_context_data",
            {"turn": 2, "revision": "source/v1", "snapshot": snapshot},
        )

    def test_history_budget_counts_escaped_slashes(self):
        history = [
            {"role": "user", "content": "旧消息 /learn " * 12},
            {"role": "assistant", "content": "旧回复"},
            {"role": "user", "content": "上一条 /debug"},
            {"role": "assistant", "content": "上一条回复"},
        ]
        latest = "当前正文"
        for content in (latest, [{"type": "text", "text": latest}]):
            with self.subTest(content=content):
                messages = [*history, {"role": "user", "content": content}]
                full, omitted = prompt_blocks(messages, 2048)
                self.assertEqual(omitted, 0)
                packed = full[0]["text"]
                exact_budget = len(packed.encode())
                self.assertEqual(prompt_blocks(messages, exact_budget), (full, 0))

                old_budget = exact_budget - 5 * packed.count(r"\u002f")
                trimmed, omitted = prompt_blocks(messages, old_budget)
                self.assertEqual(omitted, 2)
                self.assertLessEqual(len(trimmed[0]["text"].encode()), old_budget)
                self._assert_quoted_json(
                    trimmed[0]["text"], "astrbot_history",
                    {"omitted_messages": 2, "messages": history[2:]},
                )

                empty_body = json.dumps({"omitted_messages": 4, "messages": []})
                empty = f"<astrbot_history>\n{empty_body}\n</astrbot_history>\n\n{latest}"
                minimum = len(empty.encode())
                self.assertEqual(
                    prompt_blocks(messages, minimum), ([{"type": "text", "text": empty}], 4)
                )
                with self.assertRaises(AgyError) as caught:
                    prompt_blocks(messages, minimum - 1)
                self.assertEqual(caught.exception.code, "INPUT_LIMIT")

    def test_large_budget_trims_complete_tool_turns_after_escaping(self):
        settings = Settings.from_dict({"history_bytes": 180224})
        history = []
        for ident in ("old", "recent"):
            history.extend([
                {"role": "user", "content": f"{ident} question"},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": ident, "type": "function",
                    "function": {"name": "example", "arguments": '{"path":"dir/file"}'},
                }]},
                {"role": "tool", "tool_call_id": ident, "content": '结果 /<>"\n' * (settings.history_bytes // 34)},
                {"role": "assistant", "content": f"{ident} answer"},
            ])
        request = normalize(history, "current", "", [], settings.history_bytes, tools=True)
        blocks, omitted = prompt_blocks(request.messages, settings.history_bytes)
        self.assertEqual(omitted, 4)
        text = blocks[0]["text"]
        exact = len(text.encode())
        self.assertGreater(exact, settings.history_bytes * 3 // 4)
        self.assertLessEqual(exact, settings.history_bytes)
        self.assertTrue(text.endswith("\n\ncurrent"))
        self._assert_quoted_json(text, "astrbot_history", {
            "omitted_messages": 4, "messages": request.messages[4:-1],
        })
        self.assertEqual(prompt_blocks(request.messages, exact), (blocks, 4))
        self.assertEqual(prompt_blocks(request.messages, exact - 1)[1], 8)
        with self.assertRaises(AgyError) as caught:
            prompt_blocks(request.messages, settings.history_bytes * 3 // 4, protected_tool=6)
        self.assertEqual(caught.exception.code, "INPUT_LIMIT")

    def test_larger_history_budget_preserves_system_prompt_ceiling(self):
        settings = Settings.from_dict({"history_bytes": 180224})
        normalize([], "current", "s" * 160000, [], settings.history_bytes)
        with self.assertRaises(AgyError) as caught:
            normalize([], "current", "s" * 160001, [], settings.history_bytes)
        self.assertEqual(caught.exception.code, "INPUT_LIMIT")

    def test_registered_commands_are_neutralized_at_text_boundaries(self):
        value = "/learn 解释 /plan\n/compact 请问/LEARN怎么用 （/Grill-Me），`/debug`！"
        expected = (
            "/\u200blearn 解释 /\u200bplan\n/\u200bcompact 请问/\u200bLEARN怎么用 "
            "（/\u200bGrill-Me），`/\u200bdebug`！"
        )
        blocks = [{"type": "text", "text": value}]
        self.assertEqual(neutralize_slash_commands(blocks), [{"type": "text", "text": expected}])
        all_commands = " ".join(f"/{name}" for name in sorted(DEFAULT_AGY_SLASH_COMMANDS))
        blocks = [{"type": "text", "text": all_commands}]
        self.assertEqual(
            neutralize_slash_commands(blocks)[0]["text"], all_commands.replace("/", "/\u200b")
        )

    def test_sentence_endings_keep_builtin_and_dynamic_commands_protected(self):
        for name in ("plan", "review.topic"):
            for punctuation in (".", "...", "?", "!", "。", "！"):
                with self.subTest(name=name, punctuation=punctuation):
                    blocks = [{"type": "text", "text": f"/{name}{punctuation}"}]
                    protected = neutralize_slash_commands(
                        blocks, extra_commands=("review", "review.topic")
                    )
                    self.assertEqual(protected[0]["text"], f"/\u200b{name}{punctuation}")

    def test_urls_paths_xml_unknown_commands_and_idempotence(self):
        unchanged = (
            r"https://example.com/plan https://example.com/src/debug/main.py "
            r"src/debug/main.py ./src/plan.txt C:\src\plan </plan> \/plan //plan "
            "/tmp/plan.txt /tmp/plan/foo /hello /learn_more /learn-more /learn2 /\u200blearn"
        )
        blocks = [{"type": "text", "text": unchanged + " /PLAN"}]
        protected = neutralize_slash_commands(blocks)
        self.assertEqual(protected[0]["text"], unchanged + " /\u200bPLAN")
        self.assertEqual(neutralize_slash_commands(protected), protected)

    def test_dynamic_names_are_normalized_and_longest_match_wins(self):
        value = "/REVIEW.Topic /review:assign /Review /reviewXtopic /custom /plan"
        blocks = [{"type": "text", "text": value}]
        self.assertEqual(
            neutralize_slash_commands(blocks)[0]["text"], value.replace("/plan", "/\u200bplan")
        )
        self.assertEqual(
            neutralize_slash_commands(
                blocks, extra_commands=(" /Review ", "//REVIEW.TOPIC", "/review:assign", " CUSTOM "),
            )[0]["text"],
            "/\u200bREVIEW.Topic /\u200breview:assign /\u200bReview /reviewXtopic /\u200bcustom /\u200bplan",
        )
        pattern = _slash_command_pattern(frozenset({"review", "review.topic"}))
        self.assertEqual(pattern.match(value)[1], "REVIEW.Topic")

    def test_command_limit_keeps_all_builtin_commands(self):
        extras = [f"custom-{i:03}" for i in range(300)]
        names = [*sorted(DEFAULT_AGY_SLASH_COMMANDS), *extras]
        blocks = [{"type": "text", "text": " ".join(f"/{name}" for name in names)}]
        result = neutralize_slash_commands(blocks, extra_commands=reversed(extras))[0]["text"]
        tokens = result.split()
        self.assertEqual(sum(token.startswith("/\u200b") for token in tokens), 256)
        self.assertTrue(all(token.startswith("/\u200b") for token in tokens[:13]))

    def test_copies_message_parts_and_preserves_hashes(self):
        text = {"type": "text", "text": "/learn"}
        image = {"type": "image", "data": "/plan", "mimeType": "image/png"}
        request = ConversationInput("sys", [{"role": "user", "content": [text, image]}])
        original = copy.deepcopy(request.messages)
        hashes = request.hashes
        blocks, _ = prompt_blocks(request.messages, 1024)
        self.assertIs(blocks[0], text)
        self.assertIs(blocks[1], image)
        protected = neutralize_slash_commands(blocks)
        self.assertIsNot(protected[0], text)
        self.assertIsNot(protected[1], image)
        self.assertEqual(protected, [{"type": "text", "text": "/\u200blearn"}, image])
        self.assertEqual(request.messages, original)
        self.assertEqual(request.hashes, hashes)


class SlashCommandProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(fake_cli_controls())

    async def test_extra_user_content_parts_on_direct_and_runner_calls(self):
        temp = tempfile.TemporaryDirectory(prefix="agy-slash-commands-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        log = root / "cli.jsonl"
        extras = [
            {"type": "text", "text": "<RAG-Faiss-Memory>回忆/learn</RAG-Faiss-Memory>"},
            {"type": "text", "text": "Skills: /plan 和 /Review.Topic"},
        ]
        original = copy.deepcopy(extras)
        with (
            patch.dict(sys.modules, _load_provider_module(root)),
            patch.dict(os.environ, {"AGY_TEST_LOG": str(log)}),
            patch(
                "agy_provider.sessions.discover",
                AsyncMock(return_value=LaunchInfo("fake", "agy 1.5.20", False)),
            ),
            patch(
                "agy_provider.sessions.launch_args",
                return_value=[sys.executable, str(FIXTURE), "slash-commands"],
            ),
        ):
            sys.modules.pop("agy_provider.provider", None)
            module = importlib.import_module("agy_provider.provider")
            module.configure(Settings(auth_bridge=False))
            self.addCleanup(module.configure, Settings())
            provider = module.AgyProvider({"id": "slash-test", "model": "gemini-test"}, {})
            self.addAsyncCleanup(provider.terminate)

            # The runner has already appended extras to its serialized user message.
            user = {"role": "user", "content": [{"type": "text", "text": "问题"}, *extras]}
            for session_id, kwargs in (
                ("direct", {"prompt": "问题"}),
                ("runner", {"contexts": [user]}),
            ):
                with self.subTest(session_id=session_id):
                    response = await provider.text_chat(
                        session_id=session_id, extra_user_content_parts=extras, **kwargs,
                    )
                    self.assertEqual(response.completion_text, "reply:1")

        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        prompts = ["\n".join(row["texts"]) for row in rows if row["event"] == "prompt"]
        expected_extras = (
            "<RAG-Faiss-Memory>回忆/\u200blearn</RAG-Faiss-Memory>"
            "Skills: /\u200bplan 和 /\u200bReview.Topic"
        )
        self.assertEqual(prompts, [f"问题\n{expected_extras}", f"问题{expected_extras}"])
        self.assertEqual(extras, original)
