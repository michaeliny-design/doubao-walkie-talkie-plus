import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from websockets.asyncio.server import serve

from radio_agent.cloud_cascade import CascadeClient
from radio_agent.router import RouterClient, SWITCH_CONFIRM, normalize

from test_cascade import (FakeJournal, make_settings, make_cascade,
                         parse_sauc, sauc_response, server_frame, client_frame)


class FakeClient:
    def __init__(self, name, reply_text='', deepseek_key='ds-key'):
        self.name = name
        self.reply_text = reply_text
        self.calls = []
        self.ws = None
        self.interceptor = None
        self.cascade = SimpleNamespace(deepseek_api_key=deepseek_key)
        self.closed_with = []

    async def open(self):
        self.calls.append('open')
        self.ws = object()

    async def begin(self, turn):
        if self.ws is None:
            await self.open()
        self.calls.append('begin')

    async def send_audio(self, packet):
        self.calls.append('send')

    async def finish_input(self):
        self.calls.append('finish')
        return SimpleNamespace(turn=SimpleNamespace(data={'user_text': self.reply_text}),
                               audio=b'\x00\x01')

    async def close(self, reset=False):
        self.calls.append('close')
        self.ws = None
        self.closed_with.append(reset)


def make_router(active='e2e', e2e_text='', cascade_text='', deepseek_key='ds-key'):
    e2e = FakeClient('e2e', e2e_text)
    cascade = FakeClient('cascade', cascade_text, deepseek_key)
    journal = FakeJournal()
    router = RouterClient(make_settings(), journal, active=active,
                          clients={'e2e': e2e, 'cascade': cascade})
    return router, journal, e2e, cascade


class NormalizeTests(unittest.TestCase):
    def test_normalize_drops_punctuation_and_case(self):
        self.assertEqual(normalize('小台，切换到 DeepSeek！'), '小台切换到deepseek')

    def test_match_defaults(self):
        router, _, _, _ = make_router()
        self.assertEqual(router.match('小台，切换到deepseek！'), 'cascade')
        self.assertEqual(router.match('帮我换回豆包'), 'e2e')
        self.assertIsNone(router.match('今天天气怎么样'))
        self.assertIsNone(router.match(''))

    def test_match_custom_phrases_from_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / '.env'
            env_file.write_text('RADIO_SWITCH_TO_E2E=回到原模型\n', encoding='utf-8')
            journal = FakeJournal()
            e2e = FakeClient('e2e')
            cascade = FakeClient('cascade')
            router = RouterClient(make_settings(), journal, env_file=env_file,
                                  clients={'e2e': e2e, 'cascade': cascade})
            self.assertEqual(router.to_e2e, [normalize('回到原模型')])
            self.assertEqual(router.match('请回到原模型'), 'e2e')
            self.assertIsNone(router.match('换回豆包'))  # custom replaces defaults
            self.assertEqual(router.match('切换到deepseek'), 'cascade')


class RouterFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_delegation_order_and_ws_lifecycle(self):
        router, journal, e2e, cascade = make_router()
        self.assertEqual(router.active, 'e2e')
        self.assertIsNone(router.ws)
        await router.open()
        self.assertIsNotNone(router.ws)
        turn = SimpleNamespace(data={})
        turn.event = lambda *a, **k: None
        await router.begin(turn)
        await router.send_audio(b'\x00\x01')
        await router.finish_input()
        self.assertEqual(e2e.calls, ['open', 'begin', 'send', 'finish'])
        self.assertEqual(cascade.calls, [])
        await router.close()
        self.assertIsNone(router.ws)
        self.assertEqual(e2e.closed_with, [False])

    async def test_switch_to_cascade_takes_effect_next_turn(self):
        router, journal, e2e, cascade = make_router(e2e_text='小台，切换到deepseek')
        turn = SimpleNamespace(data={})
        turn.event = lambda *a, **k: None
        await router.begin(turn)
        await router.finish_input()
        self.assertEqual(router.active, 'cascade')
        self.assertIn('backend_switched', [name for name, _ in journal.events])
        # next turn goes to cascade, which self-opens
        await router.begin(turn)
        self.assertEqual(cascade.calls, ['open', 'begin'])

    async def test_switch_to_e2e_via_cascade(self):
        router, journal, e2e, cascade = make_router(active='cascade', cascade_text='换回豆包')
        turn = SimpleNamespace(data={})
        turn.event = lambda *a, **k: None
        await router.begin(turn)
        await router.finish_input()
        self.assertEqual(router.active, 'e2e')
        await router.begin(turn)
        self.assertEqual(e2e.calls, ['open', 'begin'])

    async def test_switch_rejected_without_deepseek_key(self):
        router, journal, e2e, cascade = make_router(e2e_text='切换到deepseek', deepseek_key='')
        turn = SimpleNamespace(data={})
        turn.event = lambda *a, **k: None
        await router.begin(turn)
        await router.finish_input()
        self.assertEqual(router.active, 'e2e')
        self.assertIn('switch_rejected', [name for name, _ in journal.events])
        self.assertNotIn('backend_switched', [name for name, _ in journal.events])

    async def test_same_backend_command_is_noop(self):
        router, journal, e2e, cascade = make_router(e2e_text='切换到豆包')
        turn = SimpleNamespace(data={})
        turn.event = lambda *a, **k: None
        await router.begin(turn)
        await router.finish_input()
        self.assertEqual(router.active, 'e2e')

    async def test_close_resets_both_backends(self):
        router, journal, e2e, cascade = make_router(active='cascade')
        await router.open()
        await router.close(reset=True)
        self.assertEqual(e2e.closed_with, [True])
        self.assertEqual(cascade.closed_with, [True])
        self.assertIsNone(router.ws)


class RouterCascadeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_intercepted_switch_skips_llm_and_confirms_by_tts(self):
        async def asr_service(ws):
            async for message in ws:
                kind, flags, data = parse_sauc(message)
                if kind == 0b0010 and flags & 0b0010:
                    await ws.send(sauc_response(
                        2, {'result': [{'text': '小台，换回豆包'}]}, final=True))
                    return

        async def tts_service(ws):
            async for message in ws:
                event, sid, data = client_frame(message)
                if event == 1:
                    await ws.send(server_frame(50, sid='conn'))
                elif event == 100:
                    await ws.send(server_frame(150, {}, sid))
                elif event == 102:
                    await ws.send(server_frame(352, b'\x03\x00' * 1200, sid))
                    await ws.send(server_frame(351, {'text': 'ok'}, sid))
                    await ws.send(server_frame(152, {}, sid))

        async with serve(asr_service, '127.0.0.1', 0) as asr_server, \
                serve(tts_service, '127.0.0.1', 0) as tts_server:
            asr_port = asr_server.sockets[0].getsockname()[1]
            tts_port = tts_server.sockets[0].getsockname()[1]
            journal = FakeJournal()
            settings = make_settings()
            cascade = CascadeClient(settings, journal, cascade=make_cascade(asr_port, tts_port))
            e2e = FakeClient('e2e')
            router = RouterClient(settings, journal, active='cascade',
                                  clients={'e2e': e2e, 'cascade': cascade})
            turn = journal.new_turn('conversation')
            await router.begin(turn)
            for _ in range(10):
                await router.send_audio(b'\x00\x01' * 320)
            with patch.object(CascadeClient, '_answer_streamed',
                              side_effect=AssertionError('LLM must not run for switch commands')):
                reply = await router.finish_input()

        self.assertEqual(router.active, 'e2e')
        self.assertEqual(turn.data['user_text'], '小台，换回豆包')
        self.assertEqual(turn.data['assistant_text'], SWITCH_CONFIRM)
        self.assertTrue(reply.audio)
        self.assertEqual(cascade.history, [])  # command turns do not enter LLM history
        self.assertIn('voice_command', [name for name, _ in journal.events])
        await router.close()
        self.assertIsNone(router.ws)


if __name__ == '__main__':
    unittest.main()
