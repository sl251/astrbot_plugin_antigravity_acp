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
from agy_provider.telemetry import TelemetryTracker, safe_context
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
        client = AcpClient(Settings(startup_timeout=2, request_timeout=2))
        client.session_id = 'session'
        stream = asyncio.StreamReader()
        calls = []
        snapshot = options() + [{'id': 'mode', 'currentValue': 'default'}]

        def feed(**frame):
            stream.feed_data((json.dumps({'jsonrpc': '2.0', **frame}) + '\n').encode())

        def notify(kind, **values):
            feed(method='session/update', params={
                'sessionId': 'session', 'update': {'sessionUpdate': kind, **values}})

        def write(data):
            request = json.loads(data)
            params = request['params']
            if request['method'] == 'session/set_config_option':
                calls.append((params['configId'], params['value']))
                if params['configId'] == 'model':
                    result = {'configOptions': options(MODEL, 'high')}
                else:
                    notify('config_option_update', configOptions=snapshot)
                    result = {'configOptions': snapshot}
            else:
                self.assertEqual(request['method'], 'session/prompt')
                self.assertTrue(client.active)
                notify('config_option_update', configOptions=snapshot)
                notify('usage_update', used=0, size=1048576)
                notify('usage_update', used=12345, size=1048576)
                result = {'stopReason': 'end_turn'}
            feed(id=request['id'], result=result)

        stdin = SimpleNamespace(write=write, drain=AsyncMock())
        client.proc = SimpleNamespace(returncode=None, stdout=stream, stdin=stdin)
        reader = asyncio.create_task(client._read())
        try:
            await select(client, {'configOptions': options('gemini-4-neon', 'high')},
                         MODEL + '-medium', 'default', fallback_effort='high')
            self.assertEqual(calls, [('model', MODEL), ('thought_level', 'medium')])
            self.assertEqual([event.kind async for event in client.generate('test')], ['done'])
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

        self.assertTrue(client.context_usage.model_known)
        meter = TelemetryTracker().start_turn(provider='one', session_key_raw='key', mode='chat',
                                              model=MODEL + '-medium', effort='medium')
        meter.observe_client(client)
        self.assertEqual(meter.negotiated_model, MODEL)
        context = safe_context(meter.context)
        self.assertIsNotNone(context['observed_at'])
        self.assertEqual((context['context_used'], context['context_window_size']), (12345, 1048576))
        session = Session(client=client, model=MODEL + '-medium')
        runtime = SimpleNamespace(clock=lambda: 1.0, sessions={'key': session}, retiring={}, turns={},
                                  entry_locks={}, reservations={}, admin_secret=b'fixture')
        row = session_snapshot(runtime, 'instance', 'scope')[0]
        self.assertEqual(row['negotiated_model'], MODEL)
        self.assertEqual(row['context']['context_used'], 12345)
        self.assertEqual(row['context']['context_window_size'], 1048576)

    async def test_invalid_updates_fail_closed(self):
        cases = [options('other'), options(MODEL + '-medium'), options(effort='high'), options()[1:],
                 options() + [options()[0]], None, [None],
                 [options()[0]], options() + [options()[1]], options() + [None],
                 [{'category': 'model', 'currentValue': MODEL}, options()[1]],
                 [options()[0], {'category': 'thought_level', 'id': '', 'currentValue': 'medium'}],
                 [{'id': 'shared', 'category': 'model', 'currentValue': MODEL},
                  {'id': 'shared', 'category': 'thought_level', 'currentValue': 'medium'}],
                 [{'id': 'engine', 'category': 'model', 'currentValue': MODEL},
                  {'id': 'engine', 'currentValue': MODEL}, options()[1]],
                 [options()[0], {'id': 'level', 'category': 'thought_level', 'currentValue': 'medium'},
                  {'id': 'level', 'currentValue': 'high'}],
                 options() + [{'category': 'model', 'id': 'alias', 'currentValue': MODEL}]]
        for entries in cases:
            with self.subTest(entries=entries):
                client = self.client()
                client.context_usage.observe({'used': 10, 'size': 100})
                update(client, 'config_option_update', configOptions=entries)
                self.assertFalse(client.context_usage.model_known)
                self.assertIsNone(client.context_usage.used)
                self.assertIsNone(safe_context(client.context_usage.summary())['context_used'])
        for model, selection in [(None, ModelSelection(MODEL, 'medium', 'medium')),
                                 (MODEL, None), (MODEL, ModelSelection('other', 'medium', 'medium'))]:
            with self.subTest(model=model, selection=selection):
                client = self.client()
                client.confirmed_model, client.model_selection = model, selection
                update(client, 'config_option_update', configOptions=options())
                self.assertFalse(client.context_usage.model_known)

    async def test_matching_does_not_restore_and_preserves_sample(self):
        client = self.client()
        client.context_usage.observe({'used': 10, 'size': 100})
        before = client.context_usage.summary()
        update(client, 'config_option_update', configOptions=options())
        self.assertEqual(client.context_usage.summary(), before)
        update(client, 'config_option_update', configOptions=options('other'))
        update(client, 'usage_update', used=10, size=100)
        update(client, 'config_option_update', configOptions=options())
        self.assertFalse(client.context_usage.model_known)
        self.assertEqual(client.context_usage.used, 10)
        self.assertIsNone(safe_context(client.context_usage.summary())['context_used'])

    async def test_current_model_update(self):
        for model, effort, expected in [(MODEL, 'default', True), ('other', 'default', False),
                                        (MODEL, 'medium', False), (None, 'default', False)]:
            with self.subTest(model=model, effort=effort):
                client = self.client(effort)
                client.context_usage.observe({'used': 10, 'size': 100})
                update(client, 'current_model_update', currentModelId=model)
                self.assertEqual(client.context_usage.model_known, expected)
                self.assertEqual(client.context_usage.used, 10 if expected else None)

    async def test_default_tracks_cli_level_after_model_switch(self):
        for entries, expected in (
            (options(), True), (options(effort='high'), False), (options()[:1], False),
            (options() + [options()[1]], False), (options(effort=None), False),
            (options(effort=1), False),
        ):
            with self.subTest(entries=entries):
                client = self.client()
                client.set_option = AsyncMock(return_value={'configOptions': options()})
                await select(client, {'configOptions': options('gemini-4-neon', 'high')}, MODEL, 'default')
                client.set_option.assert_awaited_once_with('model', MODEL)
                self.assertEqual(client.model_selection.effective_effort, 'default')
                update(client, 'config_option_update', configOptions=entries)
                self.assertEqual(client.context_usage.model_known, expected)

    async def test_default_without_level_only_matches_absent_level(self):
        client = self.client()
        await select(client, {'configOptions': options()[:1]}, MODEL, 'default')
        update(client, 'config_option_update', configOptions=options()[:1])
        self.assertTrue(client.context_usage.model_known)
        update(client, 'config_option_update', configOptions=options())
        self.assertFalse(client.context_usage.model_known)

    async def test_default_uses_fallback_and_category_ids_ignoring_mode(self):
        config = options(effort='high')
        config[0]['id'] = 'engine'
        config[1].update(id='reasoning', category='thought_level')
        client = self.client()
        client.set_option = AsyncMock(return_value={})
        await select(client, {'configOptions': config}, MODEL, 'default', fallback_effort='medium')
        client.set_option.assert_awaited_once_with('reasoning', 'medium')
        self.assertEqual(client.model_selection.effective_effort, 'medium')
        config[1]['currentValue'] = 'medium'
        update(client, 'config_option_update', configOptions=config + [{'id': 'mode', 'currentValue': 'plan'}])
        self.assertTrue(client.context_usage.model_known)
        config[1]['currentValue'] = 'high'
        update(client, 'config_option_update', configOptions=config)
        self.assertFalse(client.context_usage.model_known)

    async def test_legacy_set_model_echo_uses_exact_catalog_id(self):
        for model, effort in [(MODEL + '-high', 'default'), (MODEL, 'medium')]:
            with self.subTest(model=model):
                client = self.client()
                catalog = {'models': {'currentModelId': 'gemini-4-neon',
                                      'availableModels': [{'modelId': model}]}}
                receipt = {'models': {'currentModelId': model}}
                if effort != 'default':
                    receipt['configOptions'] = options()[1:]
                client.request = AsyncMock(return_value=receipt)
                await select(client, catalog, model, effort)
                client.request.assert_awaited_once_with(
                    'session/set_model', {'sessionId': 'session', 'modelId': model}, client.settings.startup_timeout)
                client.context_usage.observe({'used': 10, 'size': 100})
                update(client, 'current_model_update', currentModelId=model)
                self.assertTrue(client.context_usage.model_known)
                self.assertEqual(client.context_usage.used, 10)
                update(client, 'current_model_update', currentModelId=MODEL if model != MODEL else MODEL + '-medium')
                self.assertFalse(client.context_usage.model_known)

    async def test_unconfirmed_legacy_receipt_cannot_be_confirmed_by_update(self):
        client = self.client()
        client.request = AsyncMock(return_value={})
        await select(client, {'models': {'availableModels': [{'modelId': MODEL}]}}, MODEL, 'default')
        update(client, 'current_model_update', currentModelId=MODEL)
        self.assertFalse(client.context_usage.model_known)
