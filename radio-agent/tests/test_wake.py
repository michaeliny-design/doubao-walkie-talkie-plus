"""Wake-word matching and gating (豆包豆包). Run: pytest tests/test_wake.py"""
import asyncio
import json
import os
from pathlib import Path
import struct
import tempfile
import types
import unittest
from unittest.mock import patch

from websockets.asyncio.server import serve

from radio_agent.audio import write_wav
from radio_agent.cloud_cascade import CascadeClient, CascadeReply, CascadeSettings
from radio_agent.engine import Engine
from radio_agent.journal import Journal
from radio_agent.router import CASCADE_CONFIRM, RouterClient
from radio_agent.settings import Settings
from radio_agent.wake import WakeGate, match_wake


def server_frame(event, payload=None, sid='session'):
    binary = isinstance(payload, bytes)
    data = payload if binary else json.dumps(payload or {}).encode()
    frame = bytes((0x11, 0xb4 if binary else 0x94, 0 if binary else 0x10, 0))
    key = sid.encode()
    return frame + struct.pack('>II', event, len(key)) + key + struct.pack('>I', len(data)) + data


def client_frame(frame):
    event = struct.unpack('>I', frame[4:8])[0]
    pos, sid = 8, ''
    if event >= 100:
        n = struct.unpack('>I', frame[pos:pos + 4])[0]
        sid = frame[pos + 4:pos + 4 + n].decode()
        pos += 4 + n
    return event, sid, frame[pos + 4:]


class FakeTurn:
    def __init__(self, text=''):
        self.data = {'user_text': text, 'assistant_text': '', 'turn_id': 't'}
        self.events = []

    def event(self, name, **fields):
        self.events.append(name)

    def save(self):
        pass


class Matching(unittest.TestCase):
    def test_variants_match_and_strip(self):
        cases = {
            '豆包豆包，今天天气怎么样？': '今天天气怎么样？',
            '豆包 豆包 切换deepseek': '切换deepseek',
            '豆包，豆包！切换到DeepSeek吧': '切换到DeepSeek吧',
            '豆宝豆宝你好': '你好',
            '逗包逗包。几点了': '几点了',
            '斗宝斗宝 讲个笑话': '讲个笑话',
            'Doubao doubao, 你好': '你好',
            '喂，豆包豆包，在吗': '在吗',
            '豆包豆包': '',
        }
        for text, rest in cases.items():
            self.assertEqual(match_wake(text), (True, rest), text)

    def test_missing_or_misplaced_wake_word(self):
        for text in ('今天天气怎么样', '豆包今天天气怎么样', '豆包，切换deepseek', '我想问豆包豆包几点了',
                     '', '   ', '。。。', '豆'):
            self.assertEqual(match_wake(text)[0], False, text)

    def test_custom_wake_word(self):
        self.assertEqual(match_wake('小台小台，你好', '小台小台'), (True, '你好'))
        self.assertFalse(match_wake('豆包豆包你好', '小台小台')[0])
        with self.assertRaises(ValueError):
            match_wake('x', '，，')


class SettingsTests(unittest.TestCase):
    def load(self, **env):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, env, clear=False):
            for key in ('RADIO_WAKE_WORD', 'RADIO_WAKE_REQUIRED'):
                if key not in env:
                    os.environ.pop(key, None)
            return Settings.load(Path(d) / '.env')

    def test_defaults_and_env(self):
        s = self.load()
        self.assertEqual((s.wake_word, s.wake_required), ('豆包豆包', True))
        s = self.load(RADIO_WAKE_WORD='小台小台', RADIO_WAKE_REQUIRED='off')
        self.assertEqual((s.wake_word, s.wake_required), ('小台小台', False))
        with self.assertRaises(ValueError):
            self.load(RADIO_WAKE_REQUIRED='maybe')

    def test_gate_disabled_passes_everything_but_still_strips(self):
        gate = WakeGate(Settings(wake_required=False))
        turn = FakeTurn()
        self.assertTrue(gate('今天天气', turn))
        self.assertEqual(turn.data['command_text'], '今天天气')
        self.assertTrue(gate('豆包豆包，切换deepseek', turn))
        self.assertEqual(turn.data['command_text'], '切换deepseek')


# ---- router + cascade gating (no network) ----

class Journal_:
    def __init__(self):
        self.events = []

    def emit(self, name, *args, **fields):
        self.events.append(name)


class FakeE2E:
    ws = object()

    def __init__(self):
        self.text, self.gate = '', None

    async def finish_input(self):
        turn = FakeTurn(self.text)
        reply = types.SimpleNamespace(turn=turn, audio=bytearray(b'e2e'), sentence_ends=[3], ignored=False)
        if self.gate and not self.gate(self.text, turn):
            reply.ignored = True
        return reply

    async def close(self, reset=False):
        pass


class FakeCascade:
    ws = object()

    def __init__(self):
        self.cascade = types.SimpleNamespace(deepseek_api_key='k')
        self.spoken, self.interceptor, self.gate = [], None, None

    async def speak(self, text, turn):
        self.spoken.append(text)
        return types.SimpleNamespace(audio=bytearray(b'tts'), sentence_ends=[3])

    async def close(self, reset=False):
        pass


class RouterGating(unittest.TestCase):
    def make(self):
        e2e, cascade = FakeE2E(), FakeCascade()
        r = RouterClient(None, Journal_(), clients={'e2e': e2e, 'cascade': cascade})
        r.gate = WakeGate(Settings())
        return r, e2e, cascade

    def test_gate_reaches_both_backends(self):
        r, e2e, cascade = self.make()
        self.assertIs(e2e.gate, r.gate)
        self.assertIs(cascade.gate, r.gate)

    def test_switch_after_wake_word(self):
        r, e2e, cascade = self.make()
        e2e.text = '豆包豆包，切换deepseek'
        result = asyncio.run(r.finish_input())
        self.assertEqual(r.active, 'cascade')
        self.assertEqual(cascade.spoken, [CASCADE_CONFIRM])
        self.assertFalse(result.ignored)

    def test_switch_without_wake_word_is_ignored(self):
        r, e2e, cascade = self.make()
        e2e.text = '切换deepseek'
        result = asyncio.run(r.finish_input())
        self.assertTrue(result.ignored)
        self.assertEqual(r.active, 'e2e')
        self.assertEqual(cascade.spoken, [])


class CascadeGating(unittest.TestCase):
    def client(self, text):
        settings = Settings(api_key='test-secret-key', reply_timeout_seconds=5)
        c = CascadeClient(settings, Journal_(), cascade=CascadeSettings(deepseek_api_key='k'))
        turn = FakeTurn(text)
        c.reply = CascadeReply(turn)
        c.reply.asr_ended = c.reply.user_final = True

        async def done():
            return c.reply
        c.collector = None
        c.asr = None
        c.gate = WakeGate(settings)
        c.calls = []

        async def llm(question, turn, reply):
            c.calls.append(question)
            reply.audio.extend(b'\0\0')  # the streamed LLM->TTS path fills reply audio itself
            return '好的。'

        async def tts(text, turn, reply):
            reply.audio.extend(b'\0\0')
        c._answer_streamed, c._speak_text = llm, tts
        return c, done

    def run_finish(self, text):
        c, done = self.client(text)

        async def go():
            c.collector = asyncio.ensure_future(done())
            return await c.finish_input()
        return c, asyncio.run(go())

    def test_no_wake_word_skips_llm_and_tts(self):
        c, result = self.run_finish('今天天气怎么样')
        self.assertTrue(result.ignored)
        self.assertEqual(c.calls, [])
        self.assertEqual(bytes(result.audio), b'')
        self.assertEqual(c.history, [])

    def test_wake_word_stripped_before_llm(self):
        c, result = self.run_finish('豆包豆包，今天天气怎么样')
        self.assertFalse(result.ignored)
        self.assertEqual(c.calls, ['今天天气怎么样'])
        self.assertEqual(c.history[0]['content'], '今天天气怎么样')


# ---- e2e realtime path through the real websocket client and Engine ----

class E2EGating(unittest.IsolatedAsyncioTestCase):
    async def roundtrip(self, user_text, transmit=True, interim_at_end=False):
        received = []

        async def service(ws):
            async for message in ws:
                event, sid, data = client_frame(message)
                received.append(event)
                if event == 1:
                    await ws.send(server_frame(50, sid='connection'))
                elif event == 100:
                    received.append(json.loads(data)['dialog']['system_role'])
                    await ws.send(server_frame(150, {'dialog_id': 'dialog'}, sid))
                elif event == 400:
                    asr = [(451, {'results': [{'text': user_text, 'is_interim': False}]}), (459, {})]
                    if interim_at_end:
                        # ASR not marked final at 459: gate must wait for the first reply event.
                        asr = [(451, {'results': [{'text': '今天', 'is_interim': True}]}), (459, {}),
                               (451, {'results': [{'text': user_text, 'is_interim': False}]})]
                    for code, payload in asr + [(550, {'content': '自动回复。'}), (559, {}),
                                          (350, {'text': '自动回复。'}), (352, b'\0\0' * 2400), (351, {}), (359, {})]:
                        await ws.send(server_frame(code, payload, sid))
                elif event == 102:
                    await ws.send(server_frame(152, sid=sid))
                elif event == 2:
                    return

        with tempfile.TemporaryDirectory() as directory:
            async with serve(service, '127.0.0.1', 0) as server:
                port = server.sockets[0].getsockname()[1]
                settings = Settings(api_key='test-secret-key', endpoint=f'ws://127.0.0.1:{port}', log_dir=Path(directory))
                journal = Journal(settings, 'wake')
                source = Path(directory) / 'source.wav'
                write_wav(source, b'\0\0' * 4800, 48000)

                async def fake_tx(path, seconds, turn):
                    return {'underflows': 0, 'ptt': 'released'}
                with patch('radio_agent.engine.verify_radio'), \
                        patch('radio_agent.engine.transmit_file', side_effect=fake_tx) as tx:
                    await Engine(settings, journal).replay(source, transmit=transmit)
                journal.close()
                turn_dir = next(journal.path.glob('*/turn.json')).parent
                meta = json.loads((turn_dir / 'turn.json').read_text())
                events = ''.join(p.read_text(encoding='utf-8') for p in journal.path.glob('*.jsonl'))
                return meta, tx, received, (turn_dir / 'tx.wav').exists(), events

    async def test_missing_wake_word_no_tx_no_reply_kept(self):
        meta, tx, received, has_tx_wav, events = await self.roundtrip('今天天气怎么样')
        tx.assert_not_called()
        self.assertEqual(meta['status'], 'ignored_no_wake_word')
        self.assertEqual(meta['transmission'], 'skipped_no_wake_word')
        self.assertEqual(meta['wake_word'], 'missing')
        self.assertEqual(meta['assistant_text'], '')
        self.assertFalse(has_tx_wav)
        self.assertIn(102, received)  # session finished to stop the automatic reply
        self.assertTrue(any('豆包豆包' in r for r in received if isinstance(r, str)))
        self.assertIn('ignored_no_wake_word', events)
        self.assertIn('wake_word_missing', events)

    async def test_gate_waits_for_revised_asr_before_reply(self):
        meta, tx, _, has_tx_wav, _ = await self.roundtrip('豆包豆包，今天天气怎么样', interim_at_end=True)
        tx.assert_called_once()
        self.assertEqual(meta['wake_word'], 'detected')

    async def test_wake_word_transmits(self):
        meta, tx, _, has_tx_wav, _ = await self.roundtrip('豆包豆包，今天天气怎么样')
        tx.assert_called_once()
        self.assertEqual(meta['wake_word'], 'detected')
        self.assertEqual(meta['command_text'], '今天天气怎么样')
        self.assertEqual(meta['transmission'], 'completed')
        self.assertTrue(has_tx_wav)


class EngineSafetyNet(unittest.IsolatedAsyncioTestCase):
    async def test_client_without_gate_support_still_cannot_key_ptt(self):
        class Plain:
            ws = object()

            async def finish_input(self):
                return types.SimpleNamespace(turn=self.turn, audio=bytearray(b'\0\0' * 100), sentence_ends=[])

            async def close(self, reset=False):
                pass

        with tempfile.TemporaryDirectory() as d:
            settings = Settings(log_dir=Path(d))
            journal = Journal(settings, 'net')
            client = Plain()
            engine = Engine(settings, journal, client=client)
            client.gate = None  # simulate a backend that ignores the hook
            turn = journal.new_turn('c')
            turn.data['user_text'] = '随便聊聊'
            client.turn = turn
            with patch('radio_agent.engine.transmit_file') as tx:
                await engine.respond(turn, transmit=True)
                tx.assert_not_called()
            self.assertEqual(turn.data['transmission'], 'skipped_no_wake_word')
            journal.close()


if __name__ == '__main__':
    unittest.main()
