"""Catalog probes must not evict chat sessions or republish a stale login."""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import astrbot_stub  # noqa: F401 -- offline host logger

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.messages import normalize
from agy_provider.process import LaunchInfo
from agy_provider.sessions import Runtime, Session


class CatalogPoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.identity = self.enterContext(
            patch("agy_provider.sessions.configured_binary_identity", return_value=("fixture",))
        )
        self.enterContext(patch(
            "agy_provider.sessions.discover",
            return_value=LaunchInfo("fake", "1.5.27", False, identity=self.identity.return_value),
        ))
        self.launch = self.enterContext(patch(
            "agy_provider.sessions.launch_args",
            return_value=[sys.executable, str(Path(__file__).with_name("fake_cli.py")), "echo"],
        ))

    def runtime(self, **settings):
        runtime = Runtime(Settings(auth_bridge=False, **settings), self.root)
        self.addAsyncCleanup(runtime.close)
        return runtime

    async def test_default_pool_shares_chat_catalog_and_preserves_native_reuse(self):
        runtime = self.runtime()

        async def chat(key, history=None):
            request = normalize(history, "question", "", [], runtime.settings.history_bytes)
            async for event in runtime.stream(request, key, "gemini-test", "default"):
                if event.kind == "done":
                    answer = event.text
            return request.messages + [{"role": "assistant", "content": answer}]

        first = await chat("oldest")
        for key in ("second", "third", "fourth"):
            await chat(key)
        clients = {key: s.client for key, s in runtime.sessions.items()}
        self.assertEqual(len(clients), runtime.settings.max_sessions)
        names = await runtime.get_models()
        self.assertEqual(names, ["gemini-test", "opaque-id"])
        names.clear()
        self.assertEqual(await runtime.get_models(), ["gemini-test", "opaque-id"])
        self.assertEqual(self.launch.call_count, 4)
        self.assertEqual({k: s.client for k, s in runtime.sessions.items()}, clients)
        self.assertIsNone(runtime.telemetry.peek_tombstone("oldest"))
        await chat("oldest", first)
        self.assertTrue(runtime.telemetry.history[-1]["reused"])
        self.assertEqual(self.launch.call_count, 4)

    async def test_full_pool_refuses_expired_invalidated_and_replaced_catalogs(self):
        for reason in ("expired", "changed", "login"):
            with self.subTest(reason=reason):
                runtime = self.runtime(max_sessions=1, max_concurrent=1)
                self.identity.return_value = ("fixture",)
                self.launch.reset_mock()
                async with runtime.lease("kept", temporary=False) as session:
                    await runtime.open(session, "")
                client = session.client
                self.assertTrue(runtime.model_cache)
                if reason == "expired":
                    runtime.model_cache_time -= 301
                elif reason == "changed":
                    self.identity.return_value = ("new",)
                else:
                    runtime.invalidate_model_cache()
                with self.assertRaises(AgyError) as caught:
                    await runtime.get_models()
                self.assertEqual(caught.exception.code, "BUSY")
                self.assertIn("模型目录", caught.exception.public_message)
                self.assertIs(runtime.sessions["kept"].client, client)
                self.assertTrue(client.alive)
                self.assertEqual(runtime.active_leases, 0)
                self.assertFalse(runtime.reservations)
                self.assertFalse(runtime.retiring)
                self.assertEqual(self.launch.call_count, 1)

    async def test_anonymous_request_can_still_evict(self):
        runtime = self.runtime(max_sessions=1, max_concurrent=1)
        runtime.sessions["kept"] = Session(client=SimpleNamespace(alive=True, close=AsyncMock()))
        async with runtime.lease("anonymous", temporary=True):
            self.assertEqual(runtime.telemetry.peek_tombstone("kept"), "pool_evicted")

    async def test_login_change_during_chat_handshake_does_not_seed_cache(self):
        runtime = self.runtime(max_sessions=1, max_concurrent=1)

        async def old_catalog(*args):
            runtime.invalidate_model_cache()
            return {"models": {"availableModels": [{"modelId": "gemini-old"}]}}

        with patch("agy_provider.sessions.AcpClient.new_session", side_effect=old_catalog):
            async with runtime.lease("old", temporary=False) as session:
                await runtime.open(session, "")
        self.assertFalse(runtime.model_cache)
        with self.assertRaises(AgyError) as caught:
            await runtime.get_models()
        self.assertEqual(caught.exception.code, "BUSY")
        self.assertIn("old", runtime.sessions)

    async def test_queued_probe_reuses_catalog_published_while_waiting(self):
        for size in (1, 2):
            with self.subTest(max_sessions=size):
                runtime = self.runtime(max_sessions=size, max_concurrent=1)
                self.launch.reset_mock()
                async with runtime.lease("starting", temporary=False) as session:
                    queued = asyncio.create_task(runtime.get_models())
                    async with asyncio.timeout(2):
                        while not runtime.callers:
                            await asyncio.sleep(0)
                    await runtime.open(session, "")
                    # A long reply still holds the sole concurrent lease.
                    self.assertEqual(await asyncio.wait_for(queued, 2), ["gemini-test", "opaque-id"])
                    self.assertEqual(runtime.active_leases, 1)
                self.assertEqual(self.launch.call_count, 1)
                self.assertIs(runtime.sessions["starting"], session)
                self.assertEqual(runtime.callers, 0)
                self.assertEqual(runtime.active_leases, 0)

    async def test_queued_lookup_rechecks_login_and_cli_after_chat_publishes(self):
        for change in ("login", "cli"):
            with self.subTest(change=change):
                runtime = self.runtime(max_sessions=2, max_concurrent=1)
                self.identity.return_value = ("fixture",)
                async with runtime.lease("chat", temporary=False) as session:
                    lookup = asyncio.create_task(runtime.get_models())
                    async with asyncio.timeout(2):
                        while not runtime.callers:
                            await asyncio.sleep(0)
                    await runtime.open(session, "")
                    if change == "login":
                        runtime.invalidate_model_cache()
                    else:
                        self.identity.return_value = ("replacement",)
                    with self.assertRaises(AgyError) as caught:
                        await asyncio.wait_for(lookup, 2)
                    self.assertEqual(caught.exception.code, "MODEL" if change == "login" else "CLI_CHANGED")

    async def test_immediate_lookup_after_login_change_ignores_old_publication(self):
        runtime = self.runtime(max_sessions=2, max_concurrent=1)
        async with runtime.lease("chat", temporary=False) as session:
            old = asyncio.create_task(runtime.get_models())
            async with asyncio.timeout(2):
                while not runtime.callers:
                    await asyncio.sleep(0)
            await runtime.open(session, "")
            runtime.invalidate_model_cache()
            # The previous lookup has been signalled but has not resumed yet.
            with self.assertRaises(AgyError) as retry:
                await runtime.get_models()
            with self.assertRaises(AgyError) as stale:
                await old
            self.assertEqual(stale.exception.code, "MODEL")
            self.assertEqual(retry.exception.code, "BUSY")
        self.assertEqual(await runtime.get_models(), ["gemini-test", "opaque-id"])

    async def test_failed_probe_cleanup_counts_as_occupied_without_blocking_normal_eviction(self):
        runtime = self.runtime(max_sessions=2, max_concurrent=2)
        failed = Session(catalog_probe=True, temporary=True)
        failed.close = AsyncMock(side_effect=[OSError("synthetic"), None])
        async with runtime.pool:
            closer = runtime._retire("failed", failed)
        with self.assertRaises(OSError):
            await closer
        original = Session(client=SimpleNamespace(alive=True, close=AsyncMock()))
        runtime.sessions["chat"] = original
        async with asyncio.timeout(2):
            async with runtime.lease("new", temporary=False):
                self.assertEqual(set(runtime.sessions), {"new"})
                self.assertEqual(set(runtime.retiring), {"failed"})
                self.assertEqual(runtime.pool_stats()["active_sessions"], 2)
        await runtime.close()
        self.assertEqual(failed.close.await_count, 2)
        self.assertFalse(runtime.retiring)

    async def test_shutdown_still_cancels_probe_callers(self):
        runtime = self.runtime()
        started = asyncio.Event()

        async def slow_probe(session, system):
            started.set()
            await asyncio.Future()

        with patch.object(runtime, "open", side_effect=slow_probe):
            lookup = asyncio.create_task(runtime.get_models())
            await asyncio.wait_for(started.wait(), 2)
            await runtime.close()
            with self.assertRaises(asyncio.CancelledError):
                await lookup
            self.assertFalse(runtime.sessions)
            self.assertEqual(runtime.active_leases, 0)

    async def test_shared_probe_survives_waiter_cancel_and_preserves_chat(self):
        runtime = self.runtime(max_sessions=2, max_concurrent=1)
        chat = Session(client=SimpleNamespace(alive=True, close=AsyncMock()))
        runtime.sessions["chat"] = chat
        started, finish = asyncio.Event(), asyncio.Event()

        async def open_probe(session, system):
            self.assertTrue(session.temporary)
            session.cli_identity = self.identity.return_value
            started.set()
            await finish.wait()
            return {"models": {"availableModels": [{"modelId": "gemini-catalog"}]}}

        with patch.object(runtime, "open", side_effect=open_probe) as opened:
            first = asyncio.create_task(runtime.get_models())
            try:
                await asyncio.wait_for(started.wait(), 2)
                other = asyncio.create_task(runtime.get_models())
                await asyncio.sleep(0)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                self.assertEqual(runtime.active_leases, 1)
                self.assertEqual(len(runtime.sessions), 2)
            finally:
                finish.set()
            self.assertEqual(await other, ["gemini-catalog"])
            opened.assert_awaited_once()
            self.assertEqual(runtime.sessions, {"chat": chat})
            self.assertFalse(runtime.retiring)
            self.assertEqual(runtime.active_leases, 0)

    async def test_last_waiter_cancels_queued_probe_before_it_can_start(self):
        runtime = self.runtime(max_sessions=2, max_concurrent=1, max_pending=1)
        async with runtime.lease("busy", temporary=False):
            lookup = asyncio.create_task(runtime.get_models())
            async with asyncio.timeout(2):
                while not runtime.callers:
                    await asyncio.sleep(0)
            lookup.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await lookup
            async with asyncio.timeout(2):
                while runtime.model_refresh is not None:
                    await asyncio.sleep(0)
            self.assertEqual(runtime.callers, 0)
            self.launch.assert_not_called()
        self.assertEqual(await runtime.get_models(), ["gemini-test", "opaque-id"])

    async def test_new_chat_waits_for_live_and_retiring_probe_even_after_cancel(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                runtime = self.runtime(max_sessions=2, max_concurrent=2, max_pending=2)
                original = Session(client=SimpleNamespace(alive=True, close=AsyncMock()))
                runtime.sessions["original"] = original
                started, finish, cancelled, unwind, retiring, closed = (
                    asyncio.Event() for _ in range(6)
                )

                async def close_probe():
                    retiring.set()
                    await closed.wait()

                async def open_probe(session, system):
                    session.client = SimpleNamespace(alive=True, close=close_probe)
                    session.cli_identity = self.identity.return_value
                    started.set()
                    try:
                        await finish.wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        await unwind.wait()
                        raise
                    return {"models": {"availableModels": [{"modelId": "gemini-catalog"}]}}

                async def chat(key):
                    async with runtime.lease(key, temporary=False) as session:
                        session.client = SimpleNamespace(alive=True, close=AsyncMock())

                with patch.object(runtime, "open", side_effect=open_probe):
                    lookup = asyncio.create_task(runtime.get_models())
                    jobs = [lookup]
                    try:
                        await asyncio.wait_for(started.wait(), 2)
                        if cancel:
                            lookup.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await lookup
                            await asyncio.wait_for(cancelled.wait(), 2)
                            with self.assertRaises(AgyError) as retry:
                                await runtime.get_models()
                            self.assertEqual(retry.exception.code, "BUSY")

                        first = asyncio.create_task(chat("next"))
                        jobs.append(first)
                        await asyncio.sleep(0)
                        self.assertIs(runtime.sessions.get("original"), original)
                        self.assertEqual(runtime.callers, 1)
                        finish.set()
                        unwind.set()
                        await asyncio.wait_for(retiring.wait(), 2)
                        second = asyncio.create_task(chat("another"))
                        jobs.append(second)
                        await asyncio.sleep(0)
                        self.assertEqual(runtime.callers, 2)
                        self.assertIs(runtime.sessions.get("original"), original)
                        self.assertEqual(runtime.pool_stats()["live_processes"], 2)
                        with self.assertRaises(AgyError) as limit:
                            await chat("overflow")
                        self.assertEqual(limit.exception.code, "BUSY")
                        second.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await second
                        closed.set()
                        await asyncio.wait_for(first, 2)
                        if not cancel:
                            self.assertEqual(await lookup, ["gemini-catalog"])
                        self.assertEqual(set(runtime.sessions), {"original", "next"})
                        original.client.close.assert_not_awaited()
                        self.assertIsNone(runtime.telemetry.peek_tombstone("original"))
                        self.assertFalse(runtime.reservations)
                        self.assertEqual(runtime.callers, 0)
                        self.assertEqual(runtime.active_leases, 0)
                    finally:
                        finish.set()
                        unwind.set()
                        closed.set()
                        await asyncio.gather(*jobs, return_exceptions=True)

    async def test_warm_chat_preempts_a_slow_probe_without_cancelling_its_callers(self):
        runtime = self.runtime(max_sessions=2, max_concurrent=1)
        kept = Session(client=SimpleNamespace(alive=True, close=AsyncMock()))
        runtime.sessions["kept"] = kept
        started, stopping, release = (asyncio.Event() for _ in range(3))

        async def slow_probe(session, system):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopping.set()
                await release.wait()

        async def resume_chat():
            async with runtime.lease("kept", temporary=False) as session:
                self.assertIs(session, kept)
                self.assertEqual(runtime.active_leases, 1)

        with patch.object(runtime, "open", side_effect=slow_probe):
            lookups = [asyncio.create_task(runtime.get_models()) for _ in range(2)]
            await asyncio.wait_for(started.wait(), 2)
            chat = asyncio.create_task(resume_chat())
            try:
                await asyncio.wait_for(stopping.wait(), 2)
                self.assertFalse(chat.done())
                self.assertEqual(runtime.active_leases, 1)
                release.set()
                await asyncio.wait_for(chat, 2)
                for lookup in lookups:
                    with self.assertRaises(AgyError) as error:
                        await lookup
                    self.assertEqual(error.exception.code, "BUSY")
                self.assertEqual(runtime.sessions, {"kept": kept})
                kept.client.close.assert_not_awaited()
            finally:
                release.set()
                for task in (*lookups, chat):
                    task.cancel()
                await asyncio.gather(*lookups, chat, return_exceptions=True)

    async def test_last_waiter_cancel_and_slot_release_in_same_tick_skip_open(self):
        runtime = self.runtime(max_sessions=2, max_concurrent=1)
        runtime.active_leases = 1
        with patch.object(runtime, "open") as opened:
            lookup = asyncio.create_task(runtime.get_models())
            async with asyncio.timeout(2):
                while not runtime.callers:
                    await asyncio.sleep(0)
                async with runtime.pool:
                    # Schedule cancellation before granting the queued probe a slot.
                    lookup.cancel()
                    runtime.active_leases = 0
                    runtime.pool.notify_all()
                with self.assertRaises(asyncio.CancelledError):
                    await lookup
                while runtime.model_refresh is not None:
                    await asyncio.sleep(0)
            opened.assert_not_awaited()
            self.assertFalse(runtime.sessions)
            self.assertEqual(runtime.callers, 0)
