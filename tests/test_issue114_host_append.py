import asyncio
import base64
import binascii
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

from tests import astrbot_stub  # noqa: F401 -- install the offline host logger
from tests.fixture_env import fake_cli_controls

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.media import prepare_media
from agy_provider.messages import (
    digest,
    is_plain_assistant,
    normalize,
    plan_prompt,
    text_bytes,
)
from agy_provider.process import LaunchInfo
from agy_provider.session_policy import (
    _MAX_HOST_APPEND_BYTES,
    _MAX_HOST_APPEND_MESSAGES,
    decide_reuse,
)
from agy_provider.sessions import Runtime, Session
from agy_provider.telemetry import TurnMeter, session_turn_projection
from agy_provider.tools import ToolSnapshot

FIXTURE = Path(__file__).with_name("fake_cli.py")


def _read_cli_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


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


def _tool(name: str):
    return SimpleNamespace(
        active=True,
        name=name,
        description="desc",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
    )


def _extract_envelope(wire: str) -> tuple[dict, str]:
    prefix, current = wire.split("</astrbot_host_appended_messages>\n\n", 1)
    tag_line, body = prefix.split("\n", 1)
    assert tag_line == "<astrbot_host_appended_messages>"
    return json.loads(body), current


def _base_session(first_request, *, model="gemini-test", effort="low", **kwargs):
    defaults = dict(
        client=SimpleNamespace(alive=True, reusable=True),
        system_hash=first_request.system_hash,
        system_structured=first_request.system_structured,
        host_expected=list(first_request.hashes),
        model=model,
        effort=effort,
        tool_hash="",
        allow_builtins=False,
    )
    defaults.update(kwargs)
    return Session(**defaults)


class Issue114HostAppendPolicyTests(unittest.TestCase):
    def test_is_plain_assistant_strict_contract(self):
        self.assertTrue(is_plain_assistant({"role": "assistant", "content": "ok"}))
        self.assertTrue(is_plain_assistant({"role": "assistant", "content": "ok", "tool_calls": None}))
        self.assertTrue(is_plain_assistant({"role": "assistant", "content": "ok", "tool_calls": []}))
        for bad in (
            {"role": "user", "content": "ok"},
            {"role": "tool", "content": "ok"},
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": "   \n\t  "},
            {"role": "assistant", "content": None},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
            {"role": "assistant", "content": "ok", "tool_calls": [{"id": "c1"}]},
            {"role": "assistant", "content": "ok", "tool_calls": False},
            {"role": "assistant", "content": "ok", "tool_calls": 0},
            {"role": "assistant", "content": "ok", "tool_calls": ()},
            {"role": "assistant", "content": "ok", "tool_call_id": "c1"},
            {"role": "assistant", "content": "ok", "name": "bot"},
            {"role": "assistant", "content": "ok", "metadata": {"src": "host"}},
            {"role": "assistant", "content": "ok", "refusal": None},
        ):
            with self.subTest(message=bad):
                self.assertFalse(is_plain_assistant(bad))

    def test_message_count_threshold_8_allows_9_rebuilds(self):
        first = normalize([], "first", "sys", [], 65536)
        session = _base_session(first)

        eight = [{"role": "assistant", "content": f"msg {i}"} for i in range(_MAX_HOST_APPEND_MESSAGES)]
        req8 = normalize([*first.messages, *eight], "second", "sys", [], 65536)
        dec8 = decide_reuse(session, req8, "gemini-test", "low")
        self.assertTrue(dec8.reuse)
        self.assertEqual(dec8.history_relation, "host_append")
        self.assertEqual(dec8.reasons, [])

        nine = [*eight, {"role": "assistant", "content": "msg 8"}]
        req9 = normalize([*first.messages, *nine], "second", "sys", [], 65536)
        dec9 = decide_reuse(session, req9, "gemini-test", "low")
        self.assertFalse(dec9.reuse)
        self.assertEqual(dec9.history_relation, "append_gap")
        self.assertEqual(dec9.reasons, ["history_append_gap"])

    def test_utf8_byte_threshold_exact_16kib_and_plus_one(self):
        first = normalize([], "first", "sys", [], 65536)
        session = _base_session(first)

        # 5461 * 3 = 16383 bytes (Chinese UTF-8) + 1 ASCII byte = 16384 bytes exactly.
        # Character count is only 5462, verifying counting uses UTF-8 bytes not len(str).
        exact_single = "中" * 5461 + "a"
        self.assertEqual(len(exact_single.encode("utf-8")), _MAX_HOST_APPEND_BYTES)
        req_ok = normalize(
            [*first.messages, {"role": "assistant", "content": exact_single}],
            "second", "sys", [], 65536,
        )
        dec_ok = decide_reuse(session, req_ok, "gemini-test", "low")
        self.assertTrue(dec_ok.reuse)
        self.assertEqual(dec_ok.history_relation, "host_append")

        over_single = exact_single + "b"
        self.assertEqual(len(over_single.encode("utf-8")), _MAX_HOST_APPEND_BYTES + 1)
        req_over = normalize(
            [*first.messages, {"role": "assistant", "content": over_single}],
            "second", "sys", [], 65536,
        )
        dec_over = decide_reuse(session, req_over, "gemini-test", "low")
        self.assertFalse(dec_over.reuse)
        self.assertEqual(dec_over.history_relation, "append_gap")
        self.assertEqual(dec_over.reasons, ["history_append_gap"])

        # Multi-message sum boundary across 2 messages (UTF-8 total = 16384 vs 16385).
        part_a = "汉" * 3000  # 9000 bytes
        part_b_ok = "字" * 2461 + "x"  # 7384 bytes -> 16384 total
        req_multi_ok = normalize(
            [
                *first.messages,
                {"role": "assistant", "content": part_a},
                {"role": "assistant", "content": part_b_ok},
            ],
            "second", "sys", [], 65536,
        )
        self.assertEqual(
            decide_reuse(session, req_multi_ok, "gemini-test", "low").history_relation,
            "host_append",
        )
        req_multi_over = normalize(
            [
                *first.messages,
                {"role": "assistant", "content": part_a},
                {"role": "assistant", "content": part_b_ok + "y"},
            ],
            "second", "sys", [], 65536,
        )
        dec_multi_over = decide_reuse(session, req_multi_over, "gemini-test", "low")
        self.assertFalse(dec_multi_over.reuse)
        self.assertEqual(dec_multi_over.reasons, ["history_append_gap"])

    def test_rejects_disallowed_gap_shapes_and_fields(self):
        first = normalize([], "first", "sys", [], 65536)
        session = _base_session(first)

        bad_gaps = {
            "user_only": [{"role": "user", "content": "extra user"}],
            "mixed_assistant_user": [
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "extra user"},
            ],
            "blank_empty": [{"role": "assistant", "content": ""}],
            "blank_whitespace": [{"role": "assistant", "content": "  \t\n  "}],
            "extra_name": [{"role": "assistant", "content": "ok", "name": "bot"}],
            "extra_metadata": [{"role": "assistant", "content": "ok", "metadata": {"k": "v"}}],
            "tool_call_id": [{"role": "assistant", "content": "ok", "tool_call_id": "call-1"}],
            "list_content_flattened": [
                {"role": "assistant", "content": [{"type": "text", "text": "flattened"}]},
            ],
            "list_then_plain": [
                {"role": "assistant", "content": [{"type": "text", "text": "flattened"}]},
                {"role": "assistant", "content": "plain after list"},
            ],
        }
        for label, gap in bad_gaps.items():
            with self.subTest(case=label):
                req = normalize([*first.messages, *gap], "second", "sys", [], 65536)
                dec = decide_reuse(session, req, "gemini-test", "low")
                self.assertFalse(dec.reuse)
                self.assertEqual(dec.history_relation, "append_gap")
                self.assertEqual(dec.reasons, ["history_append_gap"])

        # Closed tool exchange and tool_calls in gap must be rejected (with tools=True).
        tool_call = {
            "id": "call-1",
            "type": "function",
            "function": {"name": "ping", "arguments": "{}"},
        }
        tool_gaps = {
            "closed_tool_exchange": [
                {"role": "assistant", "content": "calling", "tool_calls": [tool_call]},
                {"role": "tool", "tool_call_id": "call-1", "content": "pong"},
                {"role": "assistant", "content": "done"},
            ],
            "assistant_with_tool_calls_and_tool_after": [
                {"role": "assistant", "content": "", "tool_calls": [tool_call]},
                {"role": "tool", "tool_call_id": "call-1", "content": "pong"},
            ],
        }
        for label, gap in tool_gaps.items():
            with self.subTest(case=label):
                req = normalize([*first.messages, *gap], "second", "sys", [], 65536, tools=True)
                dec = decide_reuse(session, req, "gemini-test", "low")
                self.assertFalse(dec.reuse)
                self.assertEqual(dec.history_relation, "append_gap")
                self.assertEqual(dec.reasons, ["history_append_gap"])

    def test_nonplain_assistant_before_start_does_not_block_clean_suffix(self):
        # Historical non-plain assistant inside the matched expected prefix must not
        # prevent bridging a subsequent plain assistant suffix.
        prefix_msgs = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": [{"type": "text", "text": "older rich"}]},
        ]
        first = normalize(prefix_msgs, "u2", "sys", [], 65536)
        session = _base_session(first)
        req = normalize(
            [*first.messages, {"role": "assistant", "content": "[图片] 后来追加"}],
            "u3", "sys", [], 65536,
        )
        self.assertLess(req.last_nonplain_assistant, len(session.host_expected))
        dec = decide_reuse(session, req, "gemini-test", "low")
        self.assertTrue(dec.reuse)
        self.assertEqual(dec.history_relation, "host_append")

    def test_rejects_continuation_finalizing_and_late_tool_result(self):
        first = normalize([], "first", "sys", [], 65536)
        session = _base_session(first)
        gap = [{"role": "assistant", "content": "[语音] 朗读"}]
        req = normalize([*first.messages, *gap], "second", "sys", [], 65536)
        for flag in ("continuation", "finalizing", "late_tool_result"):
            with self.subTest(flag=flag):
                dec = decide_reuse(session, req, "gemini-test", "low", **{flag: True})
                self.assertFalse(dec.reuse)
                self.assertEqual(dec.history_relation, "append_gap")
                self.assertEqual(dec.reasons, ["history_append_gap"])

    def test_rejects_when_other_rebuild_reasons_present(self):
        first = normalize([], "first", "sys", [], 65536)
        gap = [{"role": "assistant", "content": "[图片] 说明"}]
        req = normalize([*first.messages, *gap], "second", "sys", [], 65536)
        snapshot = ToolSnapshot(SimpleNamespace(tools=[_tool("search")]))

        cases = [
            (
                "system_changed",
                _base_session(first, system_hash=digest("other-sys")),
                dict(model="gemini-test", effort="low"),
                "system_changed",
            ),
            (
                "model_changed",
                _base_session(first, model="other-model"),
                dict(model="gemini-test", effort="low"),
                "model_changed",
            ),
            (
                "effort_changed",
                _base_session(first, effort="high"),
                dict(model="gemini-test", effort="low"),
                "effort_changed",
            ),
            (
                "tool_hash_changed_snapshot",
                _base_session(first, tool_hash="old-hash"),
                dict(model="gemini-test", effort="low", snapshot=snapshot),
                "tool_hash_changed",
            ),
            (
                "tool_hash_changed_builtins",
                _base_session(first, allow_builtins=True),
                dict(model="gemini-test", effort="low", allow_builtins=False),
                "tool_hash_changed",
            ),
            (
                "tool_ledger_limit",
                _base_session(first, broker=SimpleNamespace(ledger_near_limit=lambda _n: True)),
                dict(model="gemini-test", effort="low"),
                "tool_ledger_limit",
            ),
            (
                "process_dead",
                _base_session(first, client=SimpleNamespace(alive=False, reusable=False)),
                dict(model="gemini-test", effort="low"),
                "process_dead",
            ),
            (
                "tombstone",
                _base_session(first),
                dict(model="gemini-test", effort="low", tombstone="manual_rebuild"),
                "manual_rebuild",
            ),
            (
                "temporary",
                _base_session(first),
                dict(model="gemini-test", effort="low", temporary=True),
                "no_identity",
            ),
        ]
        for label, session, kwargs, expected_reason in cases:
            with self.subTest(case=label):
                dec = decide_reuse(session, req, **kwargs)
                self.assertFalse(dec.reuse)
                self.assertNotEqual(dec.history_relation, "host_append")
                self.assertIn(expected_reason, dec.reasons)

    def test_telemetry_session_turn_projection_preserves_host_append(self):
        base = {
            "reused": True,
            "primary_reason": None,
            "rebuild_reasons": [],
            "history_relation": "host_append",
            "tool_handed_off": False,
            "tool_result_supplied": False,
            "fallback_allowed": True,
            "fallback_reason": None,
            "status": "ok",
            "error_code": None,
        }
        projected = session_turn_projection(base)
        self.assertTrue(projected["reused"])
        self.assertEqual(projected["history_relation"], "host_append")
        self.assertIsNone(projected["primary_reason"])
        self.assertEqual(projected["rebuild_reasons"], [])

        invalid = session_turn_projection({**base, "history_relation": "bogus"})
        self.assertEqual(invalid["history_relation"], "unknown")

    def test_plan_prompt_pure_image_and_transient_byte_accounting(self):
        png_url = _minimal_png_data_url()
        mime, b64 = png_url.split(";base64,", 1)
        image_part = {"type": "image", "mimeType": mime.removeprefix("data:"), "data": b64}
        transient = "临时数据 /plan </agy_context_data>"
        parts = {
            "version": 1,
            "source": "rag",
            "stable_system": "sys",
            "transient_data": transient,
            "source_revision": "r2",
        }
        req = normalize(
            [{"role": "assistant", "content": "[图片] 配图说明"}],
            "placeholder",
            "sys\n\n" + transient,
            [],
            4096,
            images=True,
            trusted_parts=parts,
            reuse_mode="structured",
        )
        # Replace empty user text with pure image content matching prepared media shape.
        messages = [
            {"role": "assistant", "content": "[图片] 配图说明"},
            {"role": "user", "content": [image_part]},
        ]
        plan = plan_prompt(
            messages, 4096, host_append=True,
            context=req.prompt_context, turn_index=2, had_transient=True,
        )
        rendered = plan.render()
        total = text_bytes(rendered)
        self.assertEqual(plan.current_bytes, 0)
        self.assertEqual(rendered[0]["type"], "text")
        self.assertEqual(rendered[1]["type"], "image")
        self.assertTrue(rendered[0]["text"].startswith("<astrbot_host_appended_messages>\n"))
        self.assertTrue(rendered[0]["text"].endswith("</agy_context_data>"))
        self.assertEqual(total, plan.current_bytes + plan.transient_bytes + len(plan.prefix.encode()))


class Issue114HostAppendRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(fake_cli_controls())
        self.temp = tempfile.TemporaryDirectory(prefix="agy-issue114-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log_path = self.root / "cli.jsonl"
        self.scenario_file = self.root / "scenario.txt"

    async def _run_turn(self, runtime, request, key="sess-1", model="gemini-test", effort="low"):
        text_parts = []
        done = None
        async for event in runtime.stream(request, key, model, effort):
            if event.kind == "text":
                text_parts.append(event.text)
            elif event.kind == "done":
                done = event
        return "".join(text_parts), done

    def _set_scenario(self, name: str):
        self.scenario_file.write_text(name, encoding="utf-8")

    async def test_fixtures_a_through_f_preserve_markers_and_return_to_exact(self):
        fixtures = {
            "A_image_tag": [{"role": "assistant", "content": "[图片]"}],
            "B_image_caption": [{"role": "assistant", "content": "[图片] 配图说明"}],
            "C_multi_image_caption": [{"role": "assistant", "content": "[2张图片] 两张配图说明"}],
            "D_voice_transcript": [{"role": "assistant", "content": "[语音] 朗读文本"}],
            "E_mixed_segments": [
                {"role": "assistant", "content": "先说一段正文\n[图片] 中间配图\n[语音] 最后朗读"}
            ],
            "F_consecutive_multi": [
                {"role": "assistant", "content": "第一条正文"},
                {"role": "assistant", "content": "[图片]"},
                {"role": "assistant", "content": "[图片] 配图说明"},
                {"role": "assistant", "content": "[2张图片] 两张配图说明"},
                {"role": "assistant", "content": "[语音] 朗读文本"},
                {"role": "assistant", "content": "收尾正文"},
            ],
        }
        for name, gap in fixtures.items():
            with self.subTest(fixture=name):
                log_path = self.root / f"{name}.jsonl"
                runtime = Runtime(Settings(auth_bridge=False), self.root / f"rt-{name}")
                self.addAsyncCleanup(runtime.close)
                with (
                    patch.dict(os.environ, {"AGY_TEST_LOG": str(log_path)}),
                    patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
                    patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
                ):
                    first = normalize([], "first", "sys", [], 16384)
                    answer1, _ = await self._run_turn(runtime, first, key=name)
                    hist2 = [*first.messages, {"role": "assistant", "content": answer1}, *gap]
                    second = normalize(hist2, "follow up", "sys", [], 16384)
                    answer2, _ = await self._run_turn(runtime, second, key=name)
                    session = runtime.sessions[name]
                    self.assertEqual(session.last_turn["reused"], True)
                    self.assertEqual(session.last_turn["history_relation"], "host_append")

                    hist3 = [*second.messages, {"role": "assistant", "content": answer2}]
                    third = normalize(hist3, "third turn", "sys", [], 16384)
                    await self._run_turn(runtime, third, key=name)
                    self.assertEqual(session.last_turn["reused"], True)
                    self.assertEqual(session.last_turn["history_relation"], "exact")

                prompts = [e["texts"][0] for e in _read_cli_log(log_path) if e["event"] == "prompt"]
                self.assertEqual(len(prompts), 3)
                payload, current = _extract_envelope(prompts[1])
                self.assertTrue(payload["already_sent_to_user_since_last_turn"])
                self.assertEqual(payload["messages"], gap)
                self.assertEqual(current, "follow up")
                self.assertEqual(prompts[2], "third turn")
                rec2 = runtime.telemetry.history[-2]
                self.assertEqual(rec2["history_relation"], "host_append")
                self.assertEqual(rec2["replay_bytes"], len(prompts[1].encode()) - len(current.encode()))

    async def test_escape_expansion_and_transient_over_budget_fallback_to_append_gap(self):
        # Case 1: plain content << 16 KiB, but JSON escaping of '/' and closing tag
        # expands the envelope past history_bytes.
        rt1 = Runtime(Settings(auth_bridge=False, history_bytes=4096), self.root / "rt-esc")
        self.addAsyncCleanup(rt1.close)
        with (
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
        ):
            first = normalize([], "first", "sys", [], 4096)
            answer, _ = await self._run_turn(rt1, first)
            gap_text = "</astrbot_host_appended_messages>" * 30 + "/" * 500
            self.assertLess(len(gap_text.encode()), _MAX_HOST_APPEND_BYTES)
            self.assertLess(len(gap_text.encode()) + 2, 4096)
            hist = [*first.messages, {"role": "assistant", "content": answer},
                    {"role": "assistant", "content": gap_text}]
            second = normalize(hist, "ok", "sys", [], 4096)
            out, _ = await self._run_turn(rt1, second)
            self.assertEqual(out, "reply:1")
        rec = rt1.telemetry.history[-1]
        self.assertFalse(rec["reused"])
        self.assertEqual(rec["history_relation"], "append_gap")
        self.assertEqual(rec["rebuild_reasons"], ["history_append_gap"])

        # Case 2: gap alone fits, but gap + current + transient exceeds history_bytes;
        # fallback must rebuild without stale clear tag from the previous session.
        log2 = self.root / "transient-fallback.jsonl"
        rt2 = Runtime(Settings(auth_bridge=False, history_bytes=4096), self.root / "rt-tr-fb")
        self.addAsyncCleanup(rt2.close)
        t1 = "old transient data " * 10
        parts1 = {"version": 1, "source": "rag", "stable_system": "sys",
                  "transient_data": t1, "source_revision": "r1"}
        parts_clear = {"version": 1, "source": "rag", "stable_system": "sys",
                       "transient_data": None, "source_revision": "r2"}
        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(log2)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
        ):
            first = normalize([], "first", "sys\n\n" + t1, [], 4096,
                              trusted_parts=parts1, reuse_mode="structured")
            answer, _ = await self._run_turn(rt2, first)
            self.assertTrue(rt2.sessions["sess-1"].had_transient)
            # Current turn has no transient, gap is 2500 bytes, current is 1800 bytes -> over 4096.
            hist = [*first.messages, {"role": "assistant", "content": answer},
                    {"role": "assistant", "content": "g" * 2500}]
            second = normalize(hist, "u" * 1800, "sys", [], 4096,
                               trusted_parts=parts_clear, reuse_mode="structured")
            out, _ = await self._run_turn(rt2, second)
            self.assertEqual(out, "reply:1")
            self.assertFalse(rt2.sessions["sess-1"].had_transient)
        rec2 = rt2.telemetry.history[-1]
        self.assertFalse(rec2["reused"])
        self.assertEqual(rec2["history_relation"], "append_gap")
        self.assertEqual(rec2["rebuild_reasons"], ["history_append_gap"])
        self.assertGreater(rec2["omitted_messages"], 0)
        prompts = [e["texts"][0] for e in _read_cli_log(log2) if e["event"] == "prompt"]
        self.assertNotIn("<agy_context_data>", prompts[1])

    async def test_failure_rollback_on_error_empty_and_cancel(self):
        for case, scenario, expected_code in (
            ("cli_error", "error-with-usage", "UPSTREAM"),
            ("empty_response", "empty", "EMPTY"),
        ):
            with self.subTest(case=case):
                self._set_scenario("echo")
                runtime = Runtime(Settings(auth_bridge=False), self.root / f"rt-{case}")
                self.addAsyncCleanup(runtime.close)
                with (
                    patch.dict(os.environ, {"AGY_SCENARIO_FILE": str(self.scenario_file)}),
                    patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
                    patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
                ):
                    first = normalize([], "first", "sys", [], 4096)
                    answer, _ = await self._run_turn(runtime, first, key=case)
                    session = runtime.sessions[case]
                    expected_before = list(session.host_expected)
                    window_before = list(session.sent_window.hashes)
                    turn_counter_before = session.turn_counter

                    self._set_scenario(scenario)
                    gap = [{"role": "assistant", "content": "[图片] 追加"}]
                    second = normalize(
                        [*first.messages, {"role": "assistant", "content": answer}, *gap],
                        "second", "sys", [], 4096,
                    )
                    with self.assertRaises(AgyError) as ctx:
                        await self._run_turn(runtime, second, key=case)
                    self.assertEqual(ctx.exception.code, expected_code)
                    self.assertNotIn(case, runtime.sessions)
                    self.assertEqual(session.host_expected, [])
                    self.assertIsNone(session.sent_window)
                    self.assertEqual(session.turn_counter, 0)
                    self.assertTrue(session.retire_on_release)
                    self.assertEqual(runtime.telemetry.peek_tombstone(case), "previous_error")
                    self.assertIsNone(session.last_turn)
                    projected = session_turn_projection(runtime.telemetry.history[-1])
                    self.assertEqual(projected["history_relation"], "host_append")
                    self.assertTrue(projected["reused"])
                    self.assertEqual(runtime.telemetry.history[-1]["status"], "error")

        # Partial output before error on host_append: neither ledger advances mid-turn
        # or after failure, and the session is retired with fallback blocked.
        self._set_scenario("echo")
        rt_partial = Runtime(Settings(auth_bridge=False), self.root / "rt-partial")
        self.addAsyncCleanup(rt_partial.close)
        with (
            patch.dict(os.environ, {"AGY_SCENARIO_FILE": str(self.scenario_file)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
        ):
            first = normalize([], "first", "sys", [], 4096)
            answer, _ = await self._run_turn(rt_partial, first, key="partial")
            session = rt_partial.sessions["partial"]
            expected_before = list(session.host_expected)
            window_before = list(session.sent_window.hashes)
            self._set_scenario("partial-fatal")
            second = normalize(
                [*first.messages, {"role": "assistant", "content": answer},
                 {"role": "assistant", "content": "[语音] 前情"}],
                "second", "sys", [], 4096,
            )
            seen_text = []
            meter = TurnMeter(
                rt_partial.telemetry,
                provider="acp-test", session_key="partial", mode="chat",
                model="gemini-test", effort="low",
            )
            meter.set_decision(reused=True, reasons=[], history_relation="host_append")
            with self.assertRaises(AgyError) as ctx:
                async for event in rt_partial.stream(second, "partial", "gemini-test", "low"):
                    if event.kind == "text":
                        seen_text.append(event.text)
                        meter.observe_chunk("text", event.text, streaming=True)
                        # Must not advance host_expected or sent_window before done.
                        self.assertEqual(session.host_expected, expected_before)
                        self.assertEqual(session.sent_window.hashes, window_before)
            self.assertTrue("".join(seen_text).strip())
            self.assertTrue(meter.replay_blocked)
            # Mirror provider.py guard: visible prefix forces no_retry/no_fallback.
            if meter.replay_blocked:
                ctx.exception.no_retry = ctx.exception.no_fallback = True
            meter.finish(status="error", error_code=ctx.exception.code)
            projected_with_body = session_turn_projection(rt_partial.telemetry.history[-1])
            self.assertTrue(ctx.exception.no_retry)
            self.assertTrue(ctx.exception.no_fallback)
            self.assertEqual(projected_with_body["history_relation"], "host_append")
            self.assertFalse(projected_with_body["fallback_allowed"])
            self.assertEqual(projected_with_body["fallback_reason"], "visible_prefix")
            self.assertNotIn("partial", rt_partial.sessions)
            self.assertEqual(session.host_expected, [])
            self.assertIsNone(session.sent_window)
            self.assertEqual(session.turn_counter, 0)
            self.assertIsNone(session.last_turn)
            self.assertTrue(session.retire_on_release)

        # Cancellation on host_append (cancelling task mid-flight on stalled prompt).
        self._set_scenario("echo")
        rt_cancel = Runtime(Settings(auth_bridge=False), self.root / "rt-cancel")
        self.addAsyncCleanup(rt_cancel.close)
        with (
            patch.dict(os.environ, {"AGY_SCENARIO_FILE": str(self.scenario_file)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
        ):
            first = normalize([], "first", "sys", [], 4096)
            answer, _ = await self._run_turn(rt_cancel, first, key="cancel")
            session = rt_cancel.sessions["cancel"]
            self._set_scenario("builtin-search-over-budget")
            second = normalize(
                [*first.messages, {"role": "assistant", "content": answer},
                 {"role": "assistant", "content": "[图片] 取消前"}],
                "second", "sys", [], 4096,
            )
            task = asyncio.create_task(self._run_turn(rt_cancel, second, key="cancel"))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises((asyncio.CancelledError, AgyError)):
                await task
            self.assertNotIn("cancel", rt_cancel.sessions)
            self.assertEqual(session.host_expected, [])
            self.assertIsNone(session.sent_window)
            self.assertEqual(session.turn_counter, 0)
            self.assertTrue(session.retire_on_release)
            last_row = rt_cancel.telemetry.history[-1]
            self.assertEqual(last_row["history_relation"], "host_append")
            self.assertIn(last_row["status"], {"cancelled", "error"})

    async def test_slash_commands_images_transient_and_no_save_combinations(self):
        settings = Settings(auth_bridge=False, history_bytes=8192, enable_images=True)
        runtime = Runtime(settings, self.root / "rt-combo")
        self.addAsyncCleanup(runtime.close)
        png_url = _minimal_png_data_url()
        t1 = "动态记忆一 /plan"
        t2 = "动态记忆二"
        p1 = {"version": 1, "source": "rag", "stable_system": "sys",
              "transient_data": t1, "source_revision": "r1"}
        p2 = {"version": 1, "source": "rag", "stable_system": "sys",
              "transient_data": t2, "source_revision": "r2"}
        p_clear = {"version": 1, "source": "rag", "stable_system": "sys",
                   "transient_data": None, "source_revision": "r3"}

        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "slash-commands"]),
        ):
            # Turn 1: initial structured turn with transient t1.
            first = normalize([], "hello", "sys\n\n" + t1, [], 8192,
                              trusted_parts=p1, reuse_mode="structured")
            a1, _ = await self._run_turn(runtime, first)
            session = runtime.sessions["sess-1"]
            self.assertTrue(session.had_transient)

            # Turn 2: host_append + slash commands + mixed text & image + transient update.
            gap2 = [{"role": "assistant", "content": "[图片] /plan 说明"}]
            hist2 = [*first.messages, {"role": "assistant", "content": a1}, *gap2]
            raw2, parts2 = await prepare_media(hist2, "看图 /learn /review.topic", None, [png_url], settings)
            second = normalize(raw2, "看图 /learn /review.topic", "sys\n\n" + t2, parts2, 8192,
                               images=True, trusted_parts=p2, reuse_mode="structured")
            a2, _ = await self._run_turn(runtime, second)
            rec2 = runtime.telemetry.history[-1]
            self.assertEqual(rec2["history_relation"], "host_append")
            self.assertTrue(rec2["reused"])
            self.assertEqual(rec2["prompt_bytes"], rec2["current_bytes"] + rec2["transient_wire_bytes"] + rec2["replay_bytes"])
            self.assertGreater(rec2["transient_wire_bytes"], 0)
            self.assertEqual(rec2["current_bytes"], len("看图 /\u200blearn /\u200breview.topic".encode()))
            self.assertTrue(session.had_transient)

            # Turn 3: host_append + pure image (no text) + clear_transient.
            gap3 = [{"role": "assistant", "content": "[语音] 过渡"}]
            hist3 = [*second.messages, {"role": "assistant", "content": a2}, *gap3]
            raw3, parts3 = await prepare_media(hist3, "", None, [png_url], settings)
            third = normalize(raw3, "", "sys", parts3, 8192,
                              images=True, trusted_parts=p_clear, reuse_mode="structured")
            a3, _ = await self._run_turn(runtime, third)
            rec3 = runtime.telemetry.history[-1]
            self.assertEqual(rec3["history_relation"], "host_append")
            self.assertTrue(rec3["reused"])
            self.assertEqual(rec3["current_bytes"], 0)
            self.assertGreater(rec3["transient_wire_bytes"], 0)
            self.assertEqual(rec3["prompt_bytes"], rec3["current_bytes"] + rec3["transient_wire_bytes"] + rec3["replay_bytes"])
            self.assertFalse(session.had_transient)

            # Turn 4: host_append + _no_save temporary block -> host_expected excludes temp block
            # so Turn 5 returns to exact.
            gap4 = [{"role": "assistant", "content": "[2张图片] 摘要"}]
            hist4 = [*third.messages, {"role": "assistant", "content": a3}, *gap4]
            temp_parts = [
                {"type": "text", "text": "临时提示", "_no_save": True},
                {"type": "text", "text": "持久化附言"},
            ]
            fourth = normalize(hist4, "带临时块", "sys", temp_parts, 8192,
                               images=True, trusted_parts=p_clear, reuse_mode="structured")
            a4, _ = await self._run_turn(runtime, fourth)
            rec4 = runtime.telemetry.history[-1]
            self.assertEqual(rec4["history_relation"], "host_append")
            self.assertEqual(rec4["transient_wire_bytes"], 0)
            self.assertEqual(rec4["prompt_bytes"], rec4["current_bytes"] + rec4["replay_bytes"])
            # Sent window keeps the temp block hash; host_expected stores persisted_user hash.
            self.assertNotEqual(session.host_expected[-2], session.sent_window.hashes[-2])

            hist5 = [
                *hist4,
                {"role": "user", "content": "带临时块\n持久化附言"},
                {"role": "assistant", "content": a4},
            ]
            fifth = normalize(hist5, "收尾确认", "sys", [], 8192,
                              images=True, trusted_parts=p_clear, reuse_mode="structured")
            await self._run_turn(runtime, fifth)
            self.assertEqual(session.last_turn["history_relation"], "exact")
            self.assertTrue(session.last_turn["reused"])

        events = [e for e in _read_cli_log(self.log_path) if e["event"] == "prompt"]
        self.assertEqual(len(events), 5)
        # Turn 2: prefix + neutralized current text + image + transient tag.
        t2_text = events[1]["texts"][0]
        self.assertEqual(events[1]["block_types"], ["text", "image"])
        self.assertTrue(t2_text.startswith("<astrbot_host_appended_messages>\n"))
        self.assertIn("看图 /\u200blearn /\u200breview.topic", t2_text)
        self.assertIn("<agy_context_data>", t2_text)
        self.assertLess(t2_text.index("看图"), t2_text.index("<agy_context_data>"))
        self.assertNotIn("/plan", t2_text.split("</astrbot_host_appended_messages>")[0])
        # Turn 3: pure image with envelope + clear tag in first text block, image second.
        t3_text = events[2]["texts"][0]
        self.assertEqual(events[2]["block_types"], ["text", "image"])
        self.assertTrue(t3_text.startswith("<astrbot_host_appended_messages>\n"))
        self.assertIn('"snapshot": null', t3_text)
        # Turn 4: contains temporary text on the wire.
        self.assertIn("临时提示", events[3]["texts"][0])
        self.assertIn("持久化附言", events[3]["texts"][0])

    async def test_local_history_trim_then_host_append_then_exact_keeps_both_ledgers(self):
        runtime = Runtime(Settings(auth_bridge=False, history_bytes=4096), self.root / "rt-trim")
        self.addAsyncCleanup(runtime.close)
        with (
            patch.dict(os.environ, {"AGY_TEST_LOG": str(self.log_path)}),
            patch("agy_provider.sessions.discover", AsyncMock(return_value=LaunchInfo("fake", "1.5.27", False))),
            patch("agy_provider.sessions.launch_args", return_value=[sys.executable, str(FIXTURE), "echo"]),
        ):
            older = [
                {"role": "user", "content": "x" * 2800},
                {"role": "assistant", "content": "old reply 1"},
                {"role": "user", "content": "y" * 2000},
                {"role": "assistant", "content": "old reply 2"},
            ]
            first = normalize(older, "turn 1", "sys", [], 4096)
            a1, _ = await self._run_turn(runtime, first)
            session = runtime.sessions["sess-1"]
            omitted_turn1 = session.sent_window.omitted_messages
            self.assertGreater(omitted_turn1, 0)
            self.assertEqual(
                session.sent_window.hashes,
                first.hashes[omitted_turn1:] + [digest({"role": "assistant", "content": a1})],
            )
            self.assertEqual(
                session.host_expected,
                first.hashes + [digest({"role": "assistant", "content": a1})],
            )

            gap = [{"role": "assistant", "content": "[图片] 裁剪后追加"}]
            hist2 = [*first.messages, {"role": "assistant", "content": a1}, *gap]
            second = normalize(hist2, "turn 2", "sys", [], 4096)
            a2, _ = await self._run_turn(runtime, second)
            self.assertEqual(session.last_turn["history_relation"], "host_append")
            expected2 = second.hashes + [digest({"role": "assistant", "content": a2})]
            self.assertEqual(session.host_expected, expected2)
            self.assertEqual(session.sent_window.omitted_messages, omitted_turn1)
            self.assertEqual(session.sent_window.hashes, expected2[omitted_turn1:])
            self.assertEqual(session.sent_window.window_hash, digest(session.sent_window.hashes))

            hist3 = [*second.messages, {"role": "assistant", "content": a2}]
            third = normalize(hist3, "turn 3", "sys", [], 4096)
            a3, _ = await self._run_turn(runtime, third)
            self.assertEqual(session.last_turn["history_relation"], "exact")
            expected3 = third.hashes + [digest({"role": "assistant", "content": a3})]
            self.assertEqual(session.host_expected, expected3)
            self.assertEqual(session.sent_window.omitted_messages, omitted_turn1)
            self.assertEqual(session.sent_window.hashes, expected3[omitted_turn1:])
            self.assertEqual(session.sent_window.window_hash, digest(session.sent_window.hashes))


if __name__ == "__main__":
    unittest.main()
