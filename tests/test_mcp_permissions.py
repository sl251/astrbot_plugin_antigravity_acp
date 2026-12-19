"""ACP permission is transit to the broker, never host tool approval."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.tools import ToolBroker, ToolSnapshot
from agy_provider.transport import AcpClient, PermissionDenial


class McpPermissionTests(unittest.IsolatedAsyncioTestCase):
    def client(self, names=("echo", "other")):
        settings = Settings(auth_bridge=False, enable_tools=True)
        snapshot = ToolSnapshot(SimpleNamespace(tools=[
            SimpleNamespace(name=name, active=True, description=name,
                            parameters={"type": "object", "properties": {}})
            for name in names
        ]))
        broker = ToolBroker(snapshot, settings)
        broker.session_id = "session"
        broker.turn_active = True
        client = AcpClient(settings)
        client.proc = SimpleNamespace(returncode=None)
        client.session_id = "session"
        client.active = True
        client.prompt_deadline = asyncio.get_running_loop().time() + 30
        client.tool_broker = broker
        client._write = AsyncMock()
        client._on_update({"sessionId": "session", "update": {
            "sessionUpdate": "tool_call", "toolCallId": "call-1",
            "name": "mcp_astrbot_echo", "status": "pending",
        }})
        return client, broker

    def permission(self):
        return {"jsonrpc": "2.0", "id": "permission-1",
                "method": "session/request_permission", "params": {
                    "sessionId": "session", "toolCall": {
                        "toolCallId": "call-1", "name": "mcp_astrbot_echo",
                        "status": "pending", "rawInput": {"toolSummary": "Echo"},
                    }, "options": [
                        {"optionId": "once-17", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                    ],
                }}

    async def outcome(self, client, request):
        await client._reject_request(request)
        return client._write.call_args.args[0]["result"]["outcome"]

    async def test_observed_mcp_selects_only_allow_once_without_executing(self):
        client, broker = self.client()
        selected = await self.outcome(client, self.permission())
        self.assertEqual(selected, {"outcome": "selected", "optionId": "once-17"})
        self.assertEqual(client.permission_grants, {"call-1"})
        self.assertEqual(client.permission_errors, [])
        self.assertFalse(broker.pending)
        self.assertFalse(broker.audit)
        self.assertTrue(broker.ready.empty())
        # A repeated CLI approval does not become a persistent grant.
        self.assertEqual(await self.outcome(client, self.permission()), {"outcome": "cancelled"})

    async def test_bare_wire_notification_does_not_grant_bare_permissions(self):
        client, broker = self.client(("echo", "custom.tool"))
        wire = broker.snapshot.to_wire["custom.tool"]
        args = {"value": "test"}
        client._on_update({"sessionId": "session", "update": {
            "sessionUpdate": "tool_call", "toolCallId": "bare", "name": wire, "args": args,
        }})
        self.assertEqual(broker.notifications["bare"][:2], ("custom.tool", "in_progress"))
        self.assertTrue(broker.ready.empty())
        request = self.permission()
        call = request["params"]["toolCall"]
        call.update(toolCallId="bare", name=wire, rawInput=args)
        self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
        call.update(name="mcp_astrbot_" + wire, rawInput={"value": "changed"})
        self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
        call.update(rawInput=args)
        self.assertEqual(await self.outcome(client, request), {"outcome": "selected", "optionId": "once-17"})
        broker.observe({"sessionUpdate": "tool_call_update", "toolCallId": "bare",
                        "name": wire, "status": "completed"})
        self.assertEqual(broker.notifications["bare"][1], "completed")

    async def test_bare_wire_cannot_shadow_reserved_names(self):
        _, broker = self.client(("echo", "custom.tool", "call_mcp_tool", "mcp_astrbot_missing",
                                 "mcp_other_echo", "run_command", "search_web", "read_file"))
        for name in ("unknown", "Echo", "custom.tool", "call_mcp_tool", "mcp_astrbot_missing",
                     "mcp_other_echo", "run_command", "search_web", "read_file"):
            with self.subTest(name=name):
                with self.assertRaises(AgyError) as caught:
                    broker.observe({"sessionUpdate": "tool_call", "toolCallId": "bad", "name": name,
                                    "args": {"ServerName": "other", "ToolName": "echo"}})
                self.assertEqual(caught.exception.code, "TOOL_PERMISSION")
        self.assertNotIn("bad", broker.notifications)

    async def test_removed_bare_wire_can_finish_but_cannot_start_or_gain_permission(self):
        client, broker = self.client()
        broker.observe({"sessionUpdate": "tool_call", "toolCallId": "existing", "name": "echo"})
        broker.narrow(ToolSnapshot())
        request = self.permission()
        request["params"]["toolCall"]["toolCallId"] = "existing"
        self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
        broker.observe({"sessionUpdate": "tool_call_update", "toolCallId": "existing",
                        "name": "echo", "status": "completed"})
        self.assertEqual(broker.notifications["existing"][1], "completed")
        with self.assertRaises(AgyError) as caught:
            broker.observe({"sessionUpdate": "tool_call", "toolCallId": "removed", "name": "echo"})
        self.assertEqual(caught.exception.code, "TOOL_PERMISSION")
        self.assertTrue(caught.exception.no_retry and caught.exception.no_fallback)

    async def test_bare_wire_rejects_invalid_or_conflicting_arguments(self):
        _, broker = self.client()
        for payload in ({"args": "bad"}, {"rawInput": []}, {"args": {}, "rawInput": {"x": 1}}):
            with self.subTest(payload=payload), self.assertRaises(AgyError):
                broker.observe({"sessionUpdate": "tool_call", "toolCallId": "bad",
                                "name": "echo", **payload})
            self.assertNotIn("bad", broker.notifications)

    async def test_session_and_lifecycle_must_all_be_current(self):
        cases = [
            lambda c, b, p: p.update(sessionId="foreign"),
            lambda c, b, p: p.pop("sessionId"),
            lambda c, b, p: setattr(c, "session_id", None),
            lambda c, b, p: setattr(c, "session_id", ""),
            lambda c, b, p: setattr(b, "session_id", "foreign"),
            lambda c, b, p: setattr(c, "active", False),
            lambda c, b, p: setattr(c, "closed", True),
            lambda c, b, p: setattr(c, "failed", AgyError("TRANSPORT", "closed")),
            lambda c, b, p: setattr(c.proc, "returncode", 0),
            lambda c, b, p: setattr(c, "prompt_terminal", True),
            lambda c, b, p: setattr(c, "prompt_deadline", 0),
            lambda c, b, p: setattr(b, "closed", True),
            lambda c, b, p: setattr(b, "turn_active", False),
            lambda c, b, p: setattr(c, "tool_broker", None),
        ]
        for index, mutate in enumerate(cases):
            with self.subTest(case=index):
                client, broker = self.client()
                request = self.permission()
                mutate(client, broker, request["params"])
                self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
                self.assertFalse(client.permission_grants)
                self.assertFalse(broker.pending)

    async def test_native_unknown_or_unobserved_tools_stay_denied(self):
        cases = [
            {"toolCallId": "call-1", "name": "run_command", "status": "pending"},
            {"toolCallId": "call-1", "name": "mcp_astrbot_unknown", "status": "pending"},
            {"toolCallId": "call-1", "name": "mcp_other_echo", "status": "pending"},
            {"toolCallId": "unobserved", "name": "mcp_astrbot_echo", "status": "pending"},
            {"toolCallId": "call-1", "name": "mcp_astrbot_other", "status": "pending"},
            {"toolCallId": "call-1", "title": "Run mcp_astrbot_echo", "status": "pending"},
            {"toolCallId": "", "name": "mcp_astrbot_echo", "status": "pending"},
            {"toolCallId": 1, "name": "mcp_astrbot_echo", "status": "pending"},
            {"toolCallId": "call-1", "name": "mcp_astrbot_echo", "status": "completed"},
            None,
        ]
        for call in cases:
            with self.subTest(call=call):
                client, _ = self.client()
                request = self.permission()
                request["params"]["toolCall"] = call
                self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})

    async def test_completed_failed_or_foreign_notifications_do_not_authorize(self):
        for observed in (("echo", "completed"), ("echo", "failed"), ("other", "pending")):
            with self.subTest(observed=observed):
                client, broker = self.client()
                broker.notifications["call-1"] = observed
                self.assertEqual(await self.outcome(client, self.permission()), {"outcome": "cancelled"})

    async def test_options_never_fall_back_to_persistent_or_ambiguous_grants(self):
        cases = [None, {}, [], [None], ["allow"],
                 [{"optionId": "always", "kind": "allow_always"}],
                 [{"optionId": "", "kind": "allow_once"}],
                 [{"optionId": 1, "kind": "allow_once"}],
                 [{"optionId": " ", "kind": "allow_once"}],
                 [{"optionId": "one", "kind": "allow_once"}, {"optionId": "unknown"}],
                 [{"optionId": "one", "kind": "allow_once"},
                  {"optionId": "two", "kind": "allow_once"}],
                 [{"optionId": "same", "kind": "allow_once"},
                  {"optionId": "same", "kind": "reject_once"}]]
        for options in cases:
            with self.subTest(options=options):
                client, _ = self.client()
                request = self.permission()
                request["params"]["options"] = options
                self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
        client, _ = self.client()
        request = self.permission()
        request["params"]["options"].insert(0, {"optionId": "always", "kind": "allow_always"})
        self.assertEqual(await self.outcome(client, request), {"outcome": "selected", "optionId": "once-17"})

    async def test_grant_is_recorded_before_io_yields(self):
        client, _ = self.client()
        entered, release = asyncio.Event(), asyncio.Event()
        replies = []

        async def write(reply):
            replies.append(reply)
            entered.set()
            await release.wait()

        client._write = write
        first = asyncio.create_task(client._reject_request(self.permission()))
        await entered.wait()
        self.assertEqual(client.permission_grants, {"call-1"})
        second = asyncio.create_task(client._reject_request(self.permission()))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            # Yield via the write coroutine rather than wall-clock sleeps.
            release.set()
            await asyncio.gather(first, second)
        finally:
            release.set()
            await asyncio.gather(first, second, return_exceptions=True)
        self.assertEqual([r["result"]["outcome"]["outcome"] for r in replies], ["selected", "cancelled"])

    async def test_unhashable_status_and_option_kind_fail_closed(self):
        for invalid in ([], {}, ["pending"], {"kind": "allow_once"}, 1, None):
            with self.subTest(invalid=invalid):
                client, broker = self.client()
                request = self.permission()
                request["params"]["toolCall"]["status"] = invalid
                self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
                request = self.permission()
                broker.notifications["call-1"] = ("echo", invalid)
                self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
                broker.notifications["call-1"] = ("echo", "pending")
                request["params"]["options"][0]["kind"] = invalid
                self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})

    async def test_malformed_permission_and_native_capabilities_remain_denied(self):
        for params in (None, [], "invalid"):
            client, _ = self.client()
            request = self.permission()
            request["params"] = params
            self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})
        client, _ = self.client()
        await client._reject_request({"jsonrpc": "2.0", "id": 1, "method": "fs/read_text_file", "params": {}})
        self.assertEqual(client._write.call_args.args[0]["error"]["code"], -32601)

    async def test_new_prompt_resets_grants_but_not_host_authorization(self):
        client, broker = self.client()
        await self.outcome(client, self.permission())
        self.assertEqual(client.permission_grants, {"call-1"})
        await self.outcome(client, self.permission())
        self.assertTrue(client.permission_errors)
        # Runtime clears observations before each generate; old IDs cannot carry
        # approval across turns even though the same client/process is reused.
        broker.notifications.clear()
        client.active = False
        async def next_prompt(method, params, timeout):
            self.assertTrue(client.active and broker.turn_active)
            self.assertFalse(client.permission_grants)
            self.assertFalse(client.permission_errors)
            self.assertEqual(await self.outcome(client, self.permission()), {"outcome": "cancelled"})
            client._on_update({"sessionId": "session", "update": {
                "sessionUpdate": "tool_call", "toolCallId": "call-2",
                "name": "mcp_astrbot_echo", "status": "pending",
            }})
            permission = self.permission()
            permission["params"]["toolCall"]["toolCallId"] = "call-2"
            self.assertEqual(await self.outcome(client, permission), {"outcome": "selected", "optionId": "once-17"})
            return {"stopReason": "end_turn"}

        client.request = AsyncMock(side_effect=next_prompt)
        events = [event async for event in client.generate("next")]
        self.assertEqual(events[-1].kind, "done")
        self.assertEqual(client.permission_grants, {"call-2"})
        self.assertFalse(broker.turn_active)
        self.assertEqual(await self.outcome(client, self.permission()), {"outcome": "cancelled"})

    async def test_denial_evidence_is_structured_bounded_and_prompt_scoped(self):
        client, _ = self.client()
        request = self.permission()
        request["params"]["toolCall"] = {
            "name": "browser", "toolCallId": "native-1", "status": "pending",
            "rawInput": {"secret": "must not be retained"},
        }
        await self.outcome(client, request)
        self.assertEqual(client.permission_errors, [PermissionDenial(
            "session/request_permission", "browser", "native-1"
        )])
        client.permission_errors.clear()
        for mutate in (
            lambda: request["params"].update(sessionId="foreign"),
            lambda: request["params"].pop("sessionId"),
        ):
            mutate()
            await self.outcome(client, request)
            self.assertFalse(client.permission_errors)
        request["params"]["sessionId"] = "session"
        for attr, value in (("active", False), ("prompt_terminal", True), ("prompt_deadline", 0)):
            previous = getattr(client, attr)
            setattr(client, attr, value)
            await self.outcome(client, request)
            self.assertFalse(client.permission_errors)
            setattr(client, attr, previous)
        request["params"]["toolCall"]["name"] = "x" * 1024
        request["params"]["toolCall"]["toolCallId"] = "y" * 1024
        for _ in range(130):
            await self.outcome(client, request)
        self.assertEqual(len(client.permission_errors), 128)
        self.assertEqual(len(client.permission_errors[0].tool_name), 256)
        self.assertEqual(len(client.permission_errors[0].tool_call_id), 256)

    async def test_buffered_permission_after_prompt_terminal_is_cancelled(self):
        client, broker = self.client()
        client.active = False
        client.proc.stdout = asyncio.StreamReader()
        prompt_written, permission_answered = asyncio.Event(), asyncio.Event()
        replies = []

        async def write(obj):
            if obj.get("method") == "session/prompt":
                prompt_written.set()
            else:
                replies.append(obj)
                permission_answered.set()

        client._write = write

        async def generate():
            return [event async for event in client.generate("next")]

        reader = asyncio.create_task(client._read())
        generation = asyncio.create_task(generate())
        try:
            await asyncio.wait_for(prompt_written.wait(), 1)
            terminal = {"jsonrpc": "2.0", "id": client.prompt_request_id,
                        "result": {"stopReason": "end_turn"}}
            # Both frames are buffered before reader gets a chance to resume.
            frames = (terminal, self.permission())
            client.proc.stdout.feed_data("".join(json.dumps(f) + "\n" for f in frames).encode())
            await asyncio.wait_for(permission_answered.wait(), 1)
            self.assertEqual(replies[0]["result"]["outcome"], {"outcome": "cancelled"})
            self.assertFalse(client.permission_grants)
            self.assertFalse(client.permission_errors)
            self.assertFalse(broker.turn_active)
            await asyncio.wait_for(generation, 1)
        finally:
            reader.cancel()
            generation.cancel()
            await asyncio.gather(reader, generation, return_exceptions=True)

    async def test_eager_mcp_tools_marks_always_load_in_tools_list(self):
        snapshot = ToolSnapshot(SimpleNamespace(tools=[
            SimpleNamespace(name=name, active=True, description=name,
                            parameters={"type": "object", "properties": {}})
            for name in ("echo", "other")
        ]))
        broker = ToolBroker(snapshot, Settings(
            auth_bridge=False, enable_tools=True, eager_mcp_tools=("echo",),
        ))
        listed = await broker.dispatch({"method": "tools/list"})
        by_name = {item["name"]: item for item in listed["tools"]}
        self.assertEqual(by_name["echo"].get("_meta"), {"antigravity/alwaysLoad": True})
        self.assertNotIn("_meta", by_name["other"])

        wildcard = ToolBroker(snapshot, Settings(
            auth_bridge=False, enable_tools=True, eager_mcp_tools=("*",),
        ))
        all_listed = await wildcard.dispatch({"method": "tools/list"})
        for item in all_listed["tools"]:
            self.assertEqual(item.get("_meta"), {"antigravity/alwaysLoad": True})

        with self.assertRaises(AgyError):
            Settings.from_dict({"eager_mcp_tools": [" "]})

    async def test_lazy_call_mcp_tool_wrapper_allows_authorized_host_tool(self):
        client, broker = self.client()
        payload = {"ServerName": "astrbot", "ToolName": "echo", "Arguments": {"q": "hi"}}
        client._on_update({"sessionId": "session", "update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-lazy",
            "name": "call_mcp_tool",
            "status": "pending",
            "args": payload,
            "rawInput": payload,
        }})
        self.assertEqual(broker.notifications["call-lazy"][0], "echo")
        self.assertTrue(broker.notifications["call-lazy"][3])

        # Status-only update for an already-verified wrapped call is accepted.
        client._on_update({"sessionId": "session", "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-lazy",
            "name": "call_mcp_tool",
            "status": "in_progress",
        }})

        request = self.permission()
        request["params"]["toolCall"] = {
            "toolCallId": "call-lazy",
            "name": "call_mcp_tool",
            "status": "in_progress",
            "rawInput": payload,
        }
        self.assertEqual(
            await self.outcome(client, request),
            {"outcome": "selected", "optionId": "once-17"},
        )
        # Repeated permission for the same call_mcp_tool ID is rejected.
        self.assertEqual(await self.outcome(client, request), {"outcome": "cancelled"})

        # Status-only permission frame works when wrapped call is observed and active.
        client2, _ = self.client()
        payload_no_args = {"ServerName": "astrbot", "ToolName": "other"}
        client2._on_update({"sessionId": "session", "update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-lazy-2",
            "name": "call_mcp_tool",
            "status": "pending",
            "rawInput": payload_no_args,
        }})
        req2 = self.permission()
        req2["params"]["toolCall"] = {
            "toolCallId": "call-lazy-2",
            "name": "call_mcp_tool",
            "status": "in_progress",
        }
        self.assertEqual(
            await self.outcome(client2, req2),
            {"outcome": "selected", "optionId": "once-17"},
        )

    async def test_lazy_call_mcp_tool_with_null_arguments_reaches_host(self):
        client, broker = self.client()
        payload = {"ServerName": "astrbot", "ToolName": "other", "Arguments": None}
        call = {
            "toolCallId": "call-lazy-null", "name": "call_mcp_tool", "status": "pending",
            "args": payload, "rawInput": payload,
        }
        client._on_update({"sessionId": "session", "update": {
            "sessionUpdate": "tool_call", **call,
        }})
        request = self.permission()
        request["params"]["toolCall"] = call
        self.assertEqual(await self.outcome(client, request), {
            "outcome": "selected", "optionId": "once-17",
        })

        dispatch = asyncio.create_task(broker.dispatch({
            "id": 1,
            "method": "tools/call",
            "params": {"name": "other", "arguments": None, "_meta": {
                "antigravity.google/conversation_id": "session",
                "antigravity.google/root_conversation_id": "session",
            }},
        }))
        try:
            pending = await asyncio.wait_for(broker.ready.get(), 2)
            self.assertEqual((pending.name, pending.arguments), ("other", {}))
            broker.handoff(pending)
            broker.resolve(pending.id, "ok")
            self.assertFalse((await dispatch)["isError"])
        finally:
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)

    async def test_lazy_call_mcp_tool_rejects_unauthorized_or_mutated_calls(self):
        invalid_updates = [
            {"ServerName": "other", "ToolName": "echo", "Arguments": {}},
            {"ServerName": "astrbot", "ToolName": "unknown", "Arguments": {}},
            {"ServerName": "astrbot", "ToolName": "echo", "Arguments": {}, "Extra": 1},
            {"ServerName": "astrbot", "ToolName": "echo", "Arguments": "not-a-dict"},
            "not-a-dict",
        ]
        for idx, bad_payload in enumerate(invalid_updates):
            with self.subTest(bad_payload=idx):
                _, broker = self.client()
                with self.assertRaises(AgyError) as ctx:
                    broker.observe({
                        "sessionUpdate": "tool_call",
                        "toolCallId": f"bad-{idx}",
                        "name": "call_mcp_tool",
                        "status": "pending",
                        "rawInput": bad_payload,
                    })
                self.assertEqual(ctx.exception.code, "TOOL_PERMISSION")

        # Mismatched args vs rawInput must fail closed.
        _, broker = self.client()
        with self.assertRaises(AgyError) as ctx:
            broker.observe({
                "sessionUpdate": "tool_call",
                "toolCallId": "bad-mismatch",
                "name": "call_mcp_tool",
                "status": "pending",
                "args": {"ServerName": "astrbot", "ToolName": "echo", "Arguments": {"q": "a"}},
                "rawInput": {"ServerName": "astrbot", "ToolName": "echo", "Arguments": {"q": "b"}},
            })
        self.assertEqual(ctx.exception.code, "TOOL_PERMISSION")

        # Wrapper-mode flip, mutated args, and mid-turn narrow() rejections.
        client, broker = self.client()
        payload = {"ServerName": "astrbot", "ToolName": "echo", "Arguments": {"q": "hi"}}
        broker.observe({
            "sessionUpdate": "tool_call",
            "toolCallId": "call-lazy",
            "name": "call_mcp_tool",
            "status": "pending",
            "rawInput": payload,
        })
        with self.assertRaises(AgyError) as ctx:
            broker.observe({
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-lazy",
                "name": "mcp_astrbot_echo",
                "status": "in_progress",
            })
        self.assertEqual(ctx.exception.code, "TOOL_PROTOCOL")

        flip_req = self.permission()
        flip_req["params"]["toolCall"] = {
            "toolCallId": "call-lazy",
            "name": "mcp_astrbot_echo",
            "status": "in_progress",
        }
        self.assertEqual(await self.outcome(client, flip_req), {"outcome": "cancelled"})

        mutated_req = self.permission()
        mutated_req["params"]["toolCall"] = {
            "toolCallId": "call-lazy",
            "name": "call_mcp_tool",
            "status": "in_progress",
            "rawInput": {"ServerName": "astrbot", "ToolName": "echo", "Arguments": {"q": "mutated"}},
        }
        self.assertEqual(await self.outcome(client, mutated_req), {"outcome": "cancelled"})

        # Also prevent flipping from eager mcp_astrbot_echo to call_mcp_tool.
        eager_flip_req = self.permission()
        eager_flip_req["params"]["toolCall"] = {
            "toolCallId": "call-1",
            "name": "call_mcp_tool",
            "status": "in_progress",
            "rawInput": {"ServerName": "astrbot", "ToolName": "echo"},
        }
        self.assertEqual(await self.outcome(client, eager_flip_req), {"outcome": "cancelled"})

        narrowed = ToolSnapshot(SimpleNamespace(tools=[
            SimpleNamespace(name="other", active=True, description="other",
                            parameters={"type": "object", "properties": {}})
        ]))
        broker.narrow(narrowed)
        for tc in (
            {"toolCallId": "call-lazy", "name": "call_mcp_tool", "status": "in_progress"},
            {"toolCallId": "call-lazy", "name": "call_mcp_tool", "status": "in_progress", "rawInput": payload},
        ):
            req = self.permission()
            req["params"]["toolCall"] = tc
            self.assertEqual(await self.outcome(client, req), {"outcome": "cancelled"})
