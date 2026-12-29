import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests import astrbot_stub  # noqa: F401
from agy_provider.config import Settings
from agy_provider.models import ModelSelection, select
from agy_provider.sessions import Session
from agy_provider.session_admin import session_snapshot
from agy_provider.telemetry import safe_context
from agy_provider.transport import AcpClient

MODEL = 'gemini-4-hydrogen'


def options(model=MODEL, effort='medium'):
    return [{'id': 'model', 'category': 'model', 'currentValue': model,
             'options': [{'value': 'gemini-4-neon'}, {'value': MODEL}]},
            {'id': 'thought_level', 'currentValue': effort,
             'options': [{'value': 'high'}, {'value': 'medium'}]}]


def update(client, kind, **values):
    client._on_update({'sessionId': 'session', 'update': {'sessionUpdate': kind, **values}})


class ConfigUpdateTests(unittest.IsolatedAsyncioTestCase):
    def client(self, effort='medium'):
        client = AcpClient(Settings())
        client.session_id = 'session'
        client.active = True
        client.confirmed_model = MODEL
        client.model_selection = ModelSelection(MODEL, effort, effort)
        return client

    async def test_selection_then_late_echo_and_monitoring(self):
        client = self.client()
        client.active = False
        stream = asyncio.StreamReader()
        client.proc = SimpleNamespace(returncode=None, stdout=stream)
        reader = asyncio.create_task(client._read())
        def feed(kind, **values):
            frame = {'jsonrpc': '2.0', 'method': 'session/update', 'params': {
                'sessionId': 'session', 'update': {'sessionUpdate': kind, **values}}}
            stream.feed_data((json.dumps(frame) + '\n').encode())
        first = {'configOptions': options(MODEL, 'high')}
        second = {'configOptions': options()}
        async def set_option(option, value):
            if option == 'model':
                return first
            feed('config_option_update', configOptions=options())
            await asyncio.sleep(0)
            return second
        client.set_option = AsyncMock(side_effect=set_option)
        await select(client, {'configOptions': options('gemini-4-neon', 'high')}, MODEL + '-medium', 'default')
        client.active = True
        feed('config_option_update', configOptions=options())
        feed('usage_update', used=12345, size=1048576)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        reader.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await reader
        self.assertTrue(client.context_usage.model_known)
        context = safe_context(client.context_usage.summary())
        self.assertEqual((context['context_used'], context['context_window_size']), (12345, 1048576))
        client.proc = SimpleNamespace(returncode=None)
        session = Session(client=client, model=MODEL + '-medium')
        runtime = SimpleNamespace(clock=lambda: 1.0, sessions={'key': session}, retiring={}, turns={},
                                  entry_locks={}, reservations={}, admin_secret=b'fixture')
        row = session_snapshot(runtime, 'instance', 'scope')[0]
        self.assertEqual(row['negotiated_model'], MODEL)
        self.assertEqual(row['context']['context_used'], 12345)
        self.assertEqual(row['context']['context_window_size'], 1048576)

    async def test_invalid_updates_fail_closed(self):
        cases = [options('other'), options(effort='high'), options()[1:],
                 options() + [options()[0]], None, [None],
                 [options()[0]], options() + [options()[1]]]
        for entries in cases:
            with self.subTest(entries=entries):
                client = self.client()
                client.context_usage.observe({'used': 10, 'size': 100})
                update(client, 'config_option_update', configOptions=entries)
                self.assertFalse(client.context_usage.model_known)
                self.assertIsNone(safe_context(client.context_usage.summary())['context_used'])
        client = self.client()
        client.confirmed_model = None
        update(client, 'config_option_update', configOptions=options())
        self.assertFalse(client.context_usage.model_known)

    async def test_matching_does_not_restore_and_preserves_sample(self):
        client = self.client()
        client.context_usage.observe({'used': 10, 'size': 100})
        update(client, 'config_option_update', configOptions=options())
        self.assertEqual(client.context_usage.used, 10)
        client.context_usage.model_known = False
        update(client, 'config_option_update', configOptions=options())
        self.assertFalse(client.context_usage.model_known)
        self.assertEqual(client.context_usage.used, 10)

    async def test_current_model_update(self):
        for model, effort, expected in [(MODEL, 'default', True), ('other', 'default', False),
                                        (MODEL, 'medium', False), (None, 'default', False)]:
            with self.subTest(model=model, effort=effort):
                client = self.client(effort)
                client.context_usage.observe({'used': 10, 'size': 100})
                update(client, 'current_model_update', currentModelId=model)
                self.assertEqual(client.context_usage.model_known, expected)
                self.assertEqual(client.context_usage.used, 10 if expected else None)
