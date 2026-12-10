"""Issue #77 回归测试：12306-mcp 真实 schema、ECMA-262 正则与 ReDoS 防护、方言 format、嵌套约束及跳过诊断。"""

import asyncio
import copy
import json
import os
import unittest
import time
from pathlib import Path
from types import SimpleNamespace

from tests import astrbot_stub  # noqa: F401
from agy_provider.bridge_transport import BridgeTransport, FRAME_LIMIT, encode, read_frame
from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.process import spawn, stop_process
from agy_provider.schema_regex import MAX_PATTERN_LENGTH, MAX_REGEX_WORK_UNITS, compile_ecma_regex
from agy_provider.sessions import Session, decide_reuse
from agy_provider.tools import ToolBroker, ToolSnapshot, validate, validate_schema

FIXTURE_12306 = Path(__file__).resolve().parent / "fixtures" / "12306_mcp_tools.json"


def _load_12306_tools():
    raw = json.loads(FIXTURE_12306.read_text(encoding="utf-8"))
    return [
        SimpleNamespace(
            name=item["name"],
            active=True,
            description=item["description"],
            parameters=item["inputSchema"],
        )
        for item in raw
    ]


class Issue77SchemaCompatTests(unittest.IsolatedAsyncioTestCase):
    def _broker(self, snapshot):
        broker = ToolBroker(snapshot, Settings(auth_bridge=False, enable_tools=True))
        broker.session_id = "issue77-session"
        broker.turn_active = True
        return broker

    def _req(self, name, arguments, req_id=1):
        return {
            "id": req_id,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments,
                "_meta": {
                    "antigravity.google/conversation_id": "issue77-session",
                    "antigravity.google/root_conversation_id": "issue77-session",
                },
            },
        }

    async def _round_trip(self, snapshot, name, arguments):
        broker = self._broker(snapshot)
        task = asyncio.create_task(broker.dispatch(self._req(name, arguments)))
        try:
            await asyncio.sleep(0)
            if task.done():
                await task
                self.fail(f"合法调用 {name} 未进入宿主交接队列")
            call = broker.ready.get_nowait()
            self.assertEqual(call.name, name)
            self.assertEqual(call.arguments, arguments)
            broker.handoff(call)
            broker.resolve(call.id, "ok")
            result = await asyncio.wait_for(task, 1)
            self.assertFalse(result["isError"])
            self.assertEqual(broker.audit[call.id], "completed")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_12306_mcp_all_8_tools_register_and_validate(self):
        tools = _load_12306_tools()
        self.assertEqual(len(tools), 8)
        snap = ToolSnapshot(SimpleNamespace(tools=tools))
        self.assertEqual(snap.skipped, [])
        self.assertEqual(snap.skipped_details, [])
        self.assertEqual(len(snap.tools), 8)
        self.assertEqual(
            {t["name"] for t in snap.tools},
            {
                "get-current-date",
                "get-stations-code-in-city",
                "get-station-code-of-citys",
                "get-station-code-by-names",
                "get-station-by-telecode",
                "get-tickets",
                "get-interline-tickets",
                "get-train-route-stations",
            },
        )

        # 合法参数（含 Issue #77 中原先被丢弃的三个核心查票/经停工具）应正常放行至宿主审批与执行。
        await self._round_trip(snap, "get-current-date", {})
        await self._round_trip(
            snap,
            "get-tickets",
            {
                "date": "2026-12-03",
                "fromStation": "BJP",
                "toStation": "SHH",
                "trainFilterFlags": "GDF",
                "earliestStartTime": 6,
                "latestStartTime": 22,
                "sortFlag": "startTime",
                "sortReverse": False,
                "limitedNum": 5,
                "format": "csv",
            },
        )
        await self._round_trip(
            snap,
            "get-interline-tickets",
            {
                "date": "2026-12-03",
                "fromStation": "北京",
                "toStation": "上海",
                "trainFilterFlags": "",
                "format": "json",
            },
        )
        await self._round_trip(
            snap,
            "get-train-route-stations",
            {"trainCode": "G1033", "departDate": "2026-12-03", "format": "text"},
        )

        # 非法参数必须继续被宿主原始 schema 拦截，不能因兼容而放宽校验。
        bad_cases = [
            ("get-tickets", {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "trainFilterFlags": "GX"}),
            ("get-tickets", {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "trainFilterFlags": "GD\n"}),
            ("get-tickets", {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "trainFilterFlags": "GGGGGGGGG"}),
            ("get-tickets", {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "format": "xml"}),
            ("get-tickets", {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "format": "text\n"}),
            ("get-tickets", {"date": "2026-12-3", "fromStation": "BJP", "toStation": "SHH"}),
            ("get-tickets", {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "earliestStartTime": 25}),
            ("get-tickets", {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "unknown": 1}),
            ("get-interline-tickets", {"date": "2026-12-03", "fromStation": "北京", "toStation": "上海", "format": "csv"}),
            ("get-train-route-stations", {"trainCode": "G1033", "departDate": "2026-12-03", "format": "CSV"}),
        ]
        for tool_name, bad_args in bad_cases:
            with self.subTest(tool=tool_name, args=bad_args):
                broker = self._broker(snap)
                with self.assertRaises(AgyError) as caught:
                    await broker.dispatch(self._req(tool_name, bad_args))
                self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")
                self.assertTrue(broker.ready.empty())
                self.assertFalse(broker.pending)

    def test_12306_mcp_fingerprint_and_session_reuse(self):
        tools_a = _load_12306_tools()
        tools_b = _load_12306_tools()
        snap_a = ToolSnapshot(SimpleNamespace(tools=tools_a))
        snap_b = ToolSnapshot(SimpleNamespace(tools=tools_b))
        self.assertEqual(snap_a.fingerprint, snap_b.fingerprint)

        # 修改某个参数的 pattern 后，即使工具数量相同也必须改变指纹并失效会话复用。
        tools_c = _load_12306_tools()
        for t in tools_c:
            if t.name == "get-tickets":
                t.parameters["properties"]["format"]["pattern"] = "^(text|json)$"
        snap_c = ToolSnapshot(SimpleNamespace(tools=tools_c))
        self.assertNotEqual(snap_a.fingerprint, snap_c.fingerprint)

        session = Session(
            client=SimpleNamespace(alive=True, active=True),
            model="gemini-4-hydrogen",
            effort="low",
            system_hash="sys",
            tool_hash=snap_a.fingerprint,
            host_expected=["h1"],
            sent_window=["h1"],
        )
        req = SimpleNamespace(
            hashes=["h1", "h2"],
            system_hash="sys",
            system_structured=False,
            transient_hash="",
        )
        ok_decision = decide_reuse(session, req, "gemini-4-hydrogen", "low", snap_b)
        self.assertTrue(ok_decision.reuse)
        changed_decision = decide_reuse(session, req, "gemini-4-hydrogen", "low", snap_c)
        self.assertFalse(changed_decision.reuse)
        self.assertIn("tool_hash_changed", changed_decision.reasons)

    async def test_12306_mcp_stdio_bridge_lists_and_calls_get_tickets(self):
        snap = ToolSnapshot(SimpleNamespace(tools=_load_12306_tools()))
        broker = self._broker(snap)
        broker.transport = BridgeTransport(tcp=True)
        self.addAsyncCleanup(broker.close)
        config = await broker.start()
        proc = await spawn([config["command"], *config["args"]], env={**os.environ, **config["env"]})
        self.addAsyncCleanup(stop_process, proc)

        async def rpc(payload):
            proc.stdin.write(encode({"jsonrpc": "2.0", **payload}) + b"\n")
            await proc.stdin.drain()
            return await asyncio.wait_for(read_frame(proc.stdout, 16 * FRAME_LIMIT), 5)

        await rpc({"id": 1, "method": "initialize"})
        listed = await rpc({"id": 2, "method": "tools/list"})
        self.assertEqual(len(listed["result"]["tools"]), 8)

        call_task = asyncio.create_task(rpc(self._req(
            "get-tickets",
            {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "trainFilterFlags": "G"},
            req_id=3,
        )))
        call = await asyncio.wait_for(broker.ready.get(), 3)
        broker.handoff(call)
        broker.resolve(call.id, "合成车次 G1")
        reply = await call_task
        self.assertEqual(reply["result"]["content"][0]["text"], "合成车次 G1")

        # 桥接通道同样拒绝不匹配 pattern 的参数
        bad_reply = await rpc(self._req(
            "get-tickets",
            {"date": "2026-12-03", "fromStation": "BJP", "toStation": "SHH", "trainFilterFlags": "INVALID"},
            req_id=4,
        ))
        self.assertEqual(bad_reply["error"]["message"], "TOOL_ARGUMENTS")

        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 3)

    def test_ecma262_regex_semantics(self):
        # 1) 非锚定搜索匹配（substring）
        rx_sub = compile_ecma_regex(r"[0-9]+")
        self.assertTrue(rx_sub.search("abc123def"))
        self.assertFalse(rx_sub.search("abcdef"))

        # 2) ECMA-262 '$' 不得匹配结尾换行符之前（区分于 Python re.$）
        rx_end = compile_ecma_regex(r"^ok$")
        self.assertTrue(rx_end.search("ok"))
        self.assertFalse(rx_end.search("ok\n"))
        self.assertFalse(rx_end.search("\nok"))

        # 3) ECMA-262 \d 与 \w 仅限 ASCII（不匹配阿拉伯数字或中文）
        rx_digit = compile_ecma_regex(r"^\d+$")
        self.assertTrue(rx_digit.search("0123456789"))
        self.assertFalse(rx_digit.search("١٢٣"))
        rx_word = compile_ecma_regex(r"^\w+$")
        self.assertTrue(rx_word.search("Train_01"))
        self.assertFalse(rx_word.search("北京"))

        # 4) 空字符类 [] / [^]、点号换行语义、词边界 \b/\B、命名组与行首锚定前瞻
        self.assertFalse(compile_ecma_regex(r"[]").search("a"))
        self.assertTrue(compile_ecma_regex(r"^[^]$").search("\n"))
        self.assertFalse(compile_ecma_regex(r"^.$").search("\n"))
        self.assertFalse(compile_ecma_regex(r"^.$").search("\r"))
        self.assertFalse(compile_ecma_regex(r"^.$").search("\u2028"))
        self.assertTrue(compile_ecma_regex(r"\bfoo\b").search("bar foo baz"))
        self.assertFalse(compile_ecma_regex(r"\bfoo\b").search("foobar"))
        self.assertTrue(compile_ecma_regex(r"\Bfoo\B").search("afoob"))
        self.assertTrue(compile_ecma_regex(r"^(?<fmt>text|json)$").search("json"))
        self.assertTrue(compile_ecma_regex(r"^(?:a|b){2}\u{41}\x42$").search("abAB"))

        rx_la = compile_ecma_regex(r"^(?=.*[a-z])(?=.*\d)(?!admin$)[a-z\d]{5,}$")
        self.assertTrue(rx_la.search("user1"))
        self.assertFalse(rx_la.search("admin"))
        self.assertFalse(rx_la.search("abcde"))

    async def test_redos_patterns_do_not_hang_or_block_event_loop(self):
        evil_patterns = [
            r"^(a+)+$",
            r"^([a-zA-Z]+)*$",
            r"^(a|a?)+$",
            r"^(a|aa)+b$",
            r"^(\w+\.?)+$",
            r"^(a*)*b$",
            r"^(|a)+b$",
        ]
        for pat in evil_patterns:
            with self.subTest(pattern=pat):
                schema = {
                    "type": "object",
                    "properties": {"s": {"type": "string", "pattern": pat}},
                    "required": ["s"],
                }
                snap = ToolSnapshot(SimpleNamespace(tools=[
                    SimpleNamespace(name="re_tool", active=True, description="", parameters=schema)
                ]))
                self.assertEqual(len(snap.tools), 1)
                broker = self._broker(snap)
                ticks = 0
                stop_ticker = False

                async def ticker():
                    nonlocal ticks
                    while not stop_ticker:
                        ticks += 1
                        await asyncio.sleep(0)

                ticker_task = asyncio.create_task(ticker())
                try:
                    t0 = time.perf_counter()
                    with self.assertRaises(AgyError) as caught:
                        await broker.dispatch(self._req("re_tool", {"s": "a" * 50000 + "!"}))
                    elapsed = time.perf_counter() - t0
                finally:
                    stop_ticker = True
                    await ticker_task
                self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")
                self.assertLess(elapsed, 0.25, f"ReDoS 检测耗时过长: {elapsed:.3f}s")
                self.assertGreaterEqual(ticks, 1)

    def test_malicious_and_invalid_regex_rejected_with_budget(self):
        bad_patterns = [
            "[unclosed",
            "(unclosed",
            "*abc",
            "a**",
            "(?P<x>a)",
            "(?i)abc",
            "a{5,2}",
            "[z-a]",
            r"[a-\d]",
            "\\",
            r"\Aabc",
            "(^*)",
            # 超过长度、量词、NFA 状态数或包含回溯特性
            "a" * (MAX_PATTERN_LENGTH + 1),
            "a{1,2000}",
            "(((a{10}){10}){10}){10}",
            "(" * 40 + "a" + ")" * 40,
            r"^(a+)\1$",
            r"(?<g>a)\k<g>",
            r"(?<=a)b",
            r".*(?=a+)",
            r"^(?:(?=a)a)+$",
            r"^(?=a(?=b))ab$",
        ]
        for pat in bad_patterns:
            with self.subTest(pattern=pat[:40]):
                schema = {"type": "object", "properties": {"s": {"type": "string", "pattern": pat}}}
                with self.assertRaises(AgyError) as caught:
                    validate_schema(schema)
                self.assertEqual(caught.exception.code, "TOOL_SCHEMA")

        # 运行期总步数预算耗尽也必须在受控时间内失败，且不能被 anyOf 吞掉
        dfa_blowup = {
            "type": "object",
            "properties": {
                "arr": {
                    "type": "array",
                    "items": {
                        "anyOf": [
                            {"type": "string", "pattern": "(a|b)*a(a|b){12}c"},
                            {"type": "integer"},
                        ]
                    },
                }
            },
        }
        validate_schema(dfa_blowup)
        # 交替序列使 DFA 状态数超过上限，回退到 NFA 并触发全局工作预算上限
        payload = {"arr": ["ab" * 40000] * 4}
        t0 = time.perf_counter()
        with self.assertRaises(AgyError) as caught:
            validate(payload, dfa_blowup)
        self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertGreater(MAX_REGEX_WORK_UNITS, 10000)

        # \p{L} Unicode 属性类应复用 DFA 状态转移缓存而非回退为无缓存 NFA
        # 即使后接扇出巨大的空串闭包，长输入仍保持线性耗时
        anchor_fanout = "(?:" + "|".join(["^"] * 120) + ")"
        unicode_dfa_schema = {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "pattern": f"\\p{{L}}(?:a|{anchor_fanout})*b",
                }
            },
        }
        validate_schema(unicode_dfa_schema)
        t_uni = time.perf_counter()
        validate({"text": "汉字" + ("a" * 20000) + "b"}, unicode_dfa_schema)
        with self.assertRaises(AgyError) as uni_miss:
            validate({"text": "汉" + ("a" * 20000)}, unicode_dfa_schema)
        self.assertEqual(uni_miss.exception.code, "TOOL_ARGUMENTS")
        self.assertLess(time.perf_counter() - t_uni, 1.0)

        # 当 DFA 状态数溢出回退至 NFA 时，_epsilon_closure 每步节点遍历必须计入全局预算
        closure_budget_schema = {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "pattern": f"(?:a|b)*a(?:a|b){{9}}(?:a|{anchor_fanout})*c",
                }
            },
        }
        validate_schema(closure_budget_schema)
        t_closure = time.perf_counter()
        with self.assertRaises(AgyError) as closure_err:
            validate({"text": "a" * 16000}, closure_budget_schema)
        self.assertEqual(closure_err.exception.code, "TOOL_ARGUMENTS")
        self.assertLess(time.perf_counter() - t_closure, 1.0)

    def test_format_semantics_across_json_schema_dialects(self):
        # 1) Draft-07（Zod 默认导出）：已知 format 强制校验，未知 format 放行
        draft07_schema = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {
                "d": {"type": "string", "format": "date"},
                "t": {"type": "string", "format": "time"},
                "dt": {"type": "string", "format": "date-time"},
                "dur": {"type": "string", "format": "duration"},
                "em": {"type": "string", "format": "email"},
                "host": {"type": "string", "format": "hostname"},
                "ip4": {"type": "string", "format": "ipv4"},
                "ip6": {"type": "string", "format": "ipv6"},
                "u": {"type": "string", "format": "uri"},
                "id": {"type": "string", "format": "uuid"},
                "jp": {"type": "string", "format": "json-pointer"},
                "rx": {"type": "string", "format": "regex"},
                "custom": {"type": "string", "format": "custom-vendor-token"},
                "num_fmt": {"type": ["integer", "string"], "format": "int64"},
            },
        }
        snap07 = ToolSnapshot(SimpleNamespace(tools=[
            SimpleNamespace(name="fmt07", active=True, description="", parameters=draft07_schema)
        ]))
        self.assertEqual(snap07.skipped, [])
        valid07 = {
            "d": "2026-12-03",
            "t": "08:30:00+08:00",
            "dt": "2026-12-03T08:30:00Z",
            "dur": "P1DT2H",
            "em": "user@example.com",
            "host": "api.example.com",
            "ip4": "192.0.2.1",
            "ip6": "2001:db8::1",
            "u": "https://example.com/a?x=1",
            "id": "550e8400-e29b-41d4-a716-446655440000",
            "jp": "/a/b~1c",
            "rx": "^[A-Z]+$",
            "custom": "anything-goes",
            "num_fmt": 42,
        }
        validate(valid07, snap07.to_host_schema["fmt07"])

        for field_name, bad_val in (
            ("d", "2026-02-30"),
            ("d", "20261203"),
            ("t", "25:00:00Z"),
            ("dt", "2026-12-03T08:30:00"),  # 缺少时区不符合 RFC 3339
            ("dur", "P"),
            ("em", "not-an-email"),
            ("host", "bad_host!"),
            ("ip4", "999.0.0.1"),
            ("ip6", "fe80::1%eth0"),
            ("u", "/relative/only"),
            ("id", "550e8400e29b41d4a716446655440000"),
            ("jp", "/bad~2escape"),
            ("rx", "[unclosed"),
        ):
            with self.subTest(field=field_name, value=bad_val):
                attempt = {**valid07, field_name: bad_val}
                with self.assertRaises(AgyError) as caught:
                    validate(attempt, snap07.to_host_schema["fmt07"])
                self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")

        # 2) Draft 2020-12（默认 format-annotation）：仅作标注，不拒绝非法邮箱或朴素 ISO 日期
        draft2020_schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "em": {"type": "string", "format": "email"},
                "dt": {"type": "string", "format": "date-time"},
            },
        }
        validate({"em": "not-an-email", "dt": "2026-12-03T08:30:00"}, draft2020_schema)

        # 3) Draft 2020-12 显式启用 format-assertion 词汇表：按断言严格拒绝
        draft2020_assert = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$vocabulary": {
                "https://json-schema.org/draft/2020-12/vocab/core": True,
                "https://json-schema.org/draft/2020-12/vocab/format-assertion": True,
            },
            "type": "object",
            "properties": {"em": {"type": "string", "format": "email"}},
        }
        validate({"em": "user@example.com"}, draft2020_assert)
        with self.assertRaises(AgyError):
            validate({"em": "not-an-email"}, draft2020_assert)

        # 4) RFC 3986 URI 非法字符 / 首段冒号相对引用，以及 email 与 idn-email 一致性边界
        strict_fmt_schema = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {
                "u": {"type": "string", "format": "uri"},
                "ur": {"type": "string", "format": "uri-reference"},
                "irir": {"type": "string", "format": "iri-reference"},
                "em": {"type": "string", "format": "email"},
                "iem": {"type": "string", "format": "idn-email"},
            },
        }
        validate({
            "u": "https://example.com/path?a=1#frag",
            "ur": "/123:456",
            "irir": "./123:456?q=北京",
            "em": '"a b"@example.com',
            "iem": '"中文"@example.com',
        }, strict_fmt_schema)
        validate({"iem": '"a b"@example.com'}, strict_fmt_schema)
        validate({"iem": "user@[192.0.2.1]"}, strict_fmt_schema)
        validate({"iem": "用户@例子.测试"}, strict_fmt_schema)

        for field_name, bad_val in (
            ("u", "https://example.com/a<b>c"),
            ("u", "https://example.com/a{b}"),
            ("u", "https://example.com/a`b"),
            ("ur", "123:456"),
            ("irir", "123:456"),
            ("irir", "https://example.com/a<b>c"),
            ("em", '"中文"@example.com'),
            ("iem", '"user@example.com'),
        ):
            with self.subTest(strict_field=field_name, value=bad_val):
                with self.assertRaises(AgyError) as caught:
                    validate({field_name: bad_val}, strict_fmt_schema)
                self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")

    def test_nested_advanced_keywords_and_gemini_wire_separation(self):
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://example.com/nested-tool.json",
            "$comment": "nested compatibility test",
            "type": "object",
            "properties": {
                "ratio": {"type": "number", "multipleOf": 0.1},
                "tuple": {
                    "type": "array",
                    "prefixItems": [{"type": "array"}, {"type": "integer"}],
                    "items": False,
                },
                "bag": {
                    "type": "array",
                    "items": {"type": ["string", "integer"]},
                    "contains": {"type": "integer", "minimum": 10},
                    "minContains": 1,
                    "maxContains": 2,
                },
                "tag": {"type": "string", "nullable": True, "not": {"const": "forbidden"}},
                "dyn": {
                    "type": "object",
                    "propertyNames": {"pattern": "^[a-z_]+$"},
                    "patternProperties": {"^num_": {"type": "integer"}},
                    "additionalProperties": {"type": "string"},
                },
                "mode": {"type": "string"},
                "token": {"type": "string", "writeOnly": True},
            },
            "dependentRequired": {"mode": ["token"]},
            "if": {"properties": {"mode": {"const": "strict"}}, "required": ["mode"]},
            "then": {"properties": {"token": {"minLength": 6}}},
            "else": {"properties": {"token": {"minLength": 1}}},
            "additionalProperties": False,
        }
        original = copy.deepcopy(schema)
        snap = ToolSnapshot(SimpleNamespace(tools=[
            SimpleNamespace(name="adv", active=True, description="advanced", parameters=schema)
        ]))
        self.assertEqual(snap.skipped, [])
        self.assertEqual(snap.to_host_schema["adv"], original)
        # Gemini 模型副本会为数组与元组补充单对象 items，宿主原始契约保持 items: False 与 prefixItems
        wire_props = snap.tools[0]["inputSchema"]["properties"]
        self.assertEqual(wire_props["tuple"]["items"], {"type": "string"})
        self.assertEqual(wire_props["tuple"]["prefixItems"][0]["items"], {"type": "string"})

        valid_payload = {
            "ratio": 0.3,  # 精确浮点倍数检查（避免 0.3 % 0.1 浮点误差）
            "tuple": [[1, 2], 99],
            "bag": ["a", 15],
            "tag": None,
            "dyn": {"num_a": 7, "label": "ok"},
            "mode": "strict",
            "token": "123456",
        }
        validate(valid_payload, snap.to_host_schema["adv"])

        invalid_payloads = [
            {**valid_payload, "ratio": 0.35},
            {**valid_payload, "tuple": [[1], 99, "extra"]},  # items: False 禁止第 3 项
            {**valid_payload, "bag": ["a", 1, 2]},  # 不满足 contains >= 10
            {**valid_payload, "bag": [10, 11, 12]},  # 超过 maxContains=2
            {**valid_payload, "tag": "forbidden"},  # 命中 not
            {**valid_payload, "dyn": {"BAD": "x"}},  # propertyNames 拒绝大写
            {**valid_payload, "dyn": {"num_a": "not-int"}},  # patternProperties 类型不符
            {**valid_payload, "token": "123"},  # if/then 要求 >= 6
            {"mode": "relaxed"},  # dependentRequired 缺少 token
        ]
        for bad in invalid_payloads:
            with self.subTest(bad=bad):
                with self.assertRaises(AgyError) as caught:
                    validate(bad, snap.to_host_schema["adv"])
                self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")

        # Draft-04 布尔 exclusiveMinimum / exclusiveMaximum
        draft04 = {
            "$schema": "http://json-schema.org/draft-04/schema#",
            "type": "object",
            "properties": {"v": {"type": "number", "minimum": 0, "exclusiveMinimum": True}},
        }
        validate({"v": 0.1}, draft04)
        with self.assertRaises(AgyError):
            validate({"v": 0}, draft04)

        # Draft-07 元组列表 items + additionalItems + dependencies + dependentSchemas
        draft07_tuple = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {
                "pair": {
                    "type": "array",
                    "items": [{"type": "array"}, {"type": "integer"}],
                    "additionalItems": False,
                },
                "a": {"type": "string"},
                "b": {"type": "string"},
            },
            "dependencies": {
                "a": ["b"],
                "b": {"properties": {"b": {"minLength": 2}}},
            },
        }
        snap07_tuple = ToolSnapshot(SimpleNamespace(tools=[
            SimpleNamespace(name="tuple07", active=True, description="", parameters=draft07_tuple)
        ]))
        self.assertEqual(snap07_tuple.skipped, [])
        self.assertEqual(
            snap07_tuple.tools[0]["inputSchema"]["properties"]["pair"]["items"],
            {"type": "string"},
        )
        validate({"pair": [[1], 2], "a": "x", "b": "ok"}, snap07_tuple.to_host_schema["tuple07"])
        for bad in (
            {"pair": [[1], 2, "extra"]},
            {"a": "only_a"},
            {"a": "x", "b": "1"},
        ):
            with self.assertRaises(AgyError):
                validate(bad, snap07_tuple.to_host_schema["tuple07"])

    async def test_dispatch_checks_argument_budget_before_regex_matching(self):
        schema = {
            "type": "object",
            "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}},
            "required": ["s"],
        }
        snap = ToolSnapshot(SimpleNamespace(tools=[
            SimpleNamespace(name="budget_tool", active=True, description="", parameters=schema)
        ]))
        broker = self._broker(snap)
        oversized = {"s": "a" * (FRAME_LIMIT // 2 + 100)}
        with self.assertRaises(AgyError) as caught:
            await broker.dispatch(self._req("budget_tool", oversized))
        self.assertEqual(caught.exception.code, "TOOL_ARGUMENTS")
        self.assertIn("预算", caught.exception.public_message)

    def test_skip_diagnostics_log_safe_details_and_preserve_privacy(self):
        bad_ref = SimpleNamespace(
            name="mcp__srv__bad_ref_tool",
            active=True,
            description="SECRET_DESC_DO_NOT_LOG",
            parameters={
                "type": "object",
                "properties": {
                    "field_x": {
                        "$ref": "#/defs/Secret",
                        "default": "SECRET_DEFAULT_VAL",
                    }
                },
            },
        )
        bad_regex = SimpleNamespace(
            name="ctrl\nname\x1b[31m",
            active=True,
            description="",
            parameters={
                "type": "object",
                "properties": {"code": {"type": "string", "pattern": "(unclosed_SECRET_REGEX"}},
            },
        )
        good_tool = SimpleNamespace(
            name="good_echo",
            active=True,
            description="",
            parameters={"type": "object", "properties": {"q": {"type": "string"}}},
        )
        snap = ToolSnapshot(SimpleNamespace(tools=[bad_ref, bad_regex, good_tool]))
        self.assertEqual(len(snap.tools), 1)
        self.assertEqual(snap.skipped, ["TOOL_SCHEMA", "TOOL_SCHEMA"])
        # snap.skipped 继续遵守脱敏边界，不含原始工具名或敏感负载
        for item in snap.skipped:
            self.assertNotIn("bad_ref_tool", item)
            self.assertNotIn("SECRET", item)

        summary = snap.skip_summary()
        self.assertIn("mcp__srv__bad_ref_tool", summary)
        self.assertIn("unsupported_keyword=$ref", summary)
        self.assertIn("properties.field_x", summary)
        self.assertIn("invalid_pattern", summary)
        self.assertIn("properties.code.pattern", summary)
        self.assertNotIn("\n", summary)
        self.assertNotIn("\x1b", summary)
        self.assertNotIn("SECRET_DESC_DO_NOT_LOG", summary)
        self.assertNotIn("SECRET_DEFAULT_VAL", summary)
        self.assertNotIn("SECRET_REGEX", summary)

    def test_skip_diagnostics_distinguish_literal_placeholder_from_blank_name(self):
        tools = [
            SimpleNamespace(name=name, description="", parameters={"type": "string"})
            for name in ("<empty>", " \t", "")
        ]
        snapshot = ToolSnapshot(SimpleNamespace(tools=tools))

        self.assertEqual(
            [item["tool"] for item in snapshot.skipped_details],
            ["<empty>", "<blank#1>", "<invalid#2>"],
        )


if __name__ == "__main__":
    unittest.main()
