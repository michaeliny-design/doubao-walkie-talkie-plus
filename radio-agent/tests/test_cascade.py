import asyncio
import gzip
import json
import struct
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from websockets.asyncio.server import serve

from radio_agent.protocol import encode
from radio_agent.cloud_cascade import (
    CascadeClient, CascadeError, CascadeSettings, SentenceSplitter, build_system_role,
    sauc_json_request, sauc_audio_request, sauc_decode, tts_decode, split_sentences,
    iter_sse_content)


def parse_sauc(frame):
    kind, flags = frame[1] >> 4, frame[1] & 15
    pos = 4 + (4 if flags & 1 else 0)  # sequence number is present when flag bit 0 is set
    size = struct.unpack('>I', frame[pos:pos + 4])[0]
    data = frame[pos + 4:pos + 4 + size]
    if frame[2] & 15:
        data = gzip.decompress(data)
    return kind, flags, data


def sauc_response(sequence, payload, final=False):
    data = gzip.compress(json.dumps(payload).encode())
    flags = 0b0011 if final else 0b0001
    return bytes((0x11, 0b1001 << 4 | flags, 0x11, 0)) + struct.pack('>II', sequence, len(data)) + data


def sauc_error(code, message):
    data = message.encode()
    return bytes((0x11, 0xF0, 0x00, 0)) + struct.pack('>II', code, len(data)) + data


def server_frame(event, payload=None, sid='session'):
    binary = isinstance(payload, bytes)
    data = payload if binary else json.dumps(payload or {}).encode()
    frame = bytes((0x11, 0xb4 if binary else 0x94, 0 if binary else 0x10, 0))
    key = sid.encode()
    return frame + struct.pack('>II', event, len(key)) + key + struct.pack('>I', len(data)) + data


def client_frame(frame):
    event = struct.unpack('>I', frame[4:8])[0]
    pos = 8
    sid = ''
    if event >= 100:
        n = struct.unpack('>I', frame[pos:pos + 4])[0]
        sid = frame[pos + 4:pos + 4 + n].decode()
        pos += 4 + n
    n = struct.unpack('>I', frame[pos:pos + 4])[0]
    return event, sid, frame[pos + 4:]


class FakeTurn:
    def __init__(self, turn_id):
        self.turn_id = turn_id
        self.data = dict(user_text='', user_text_status='missing', assistant_text='',
                         assistant_text_status='missing', spoken_text='')
        self.audio_writes = []
        self.events = []

    def save(self):
        pass

    def event(self, event, **fields):
        self.events.append(event)

    def audio(self, name, data):
        self.audio_writes.append((name, bytes(data)))


class FakeJournal:
    def __init__(self):
        self.events = []
        self.turns = 0

    def emit(self, event, **fields):
        self.events.append((event, {k: str(v) for k, v in fields.items()}))

    def new_turn(self, conversation_id):
        self.turns += 1
        return FakeTurn(f'{self.turns:04d}')


def make_settings():
    return SimpleNamespace(api_key='volc-test-key', app_id='', access_key='',
                           reply_timeout_seconds=10,
                           require_credentials=lambda: None)


def make_cascade(asr_port, tts_port):
    return CascadeSettings(backend='cascade', deepseek_api_key='ds-test-key',
                           asr_endpoint=f'ws://127.0.0.1:{asr_port}',
                           tts_endpoint=f'ws://127.0.0.1:{tts_port}',
                           asr_send_interval=0.02)


class FrameTests(unittest.TestCase):
    def test_full_client_request_header_bytes(self):
        frame = sauc_json_request({'request': {'model_name': 'bigmodel'}})
        self.assertEqual(list(frame[:4]), [0x11, 0x11, 0x11, 0])
        kind, flags, data = parse_sauc(frame)
        self.assertEqual((kind, flags), (0b0001, 0b0001))
        self.assertEqual(json.loads(data)['request']['model_name'], 'bigmodel')

    def test_audio_request_flags_and_negative_packet(self):
        pcm = b'\x00\x01' * 320
        kind, flags, data = parse_sauc(sauc_audio_request(pcm, sequence=2))
        self.assertEqual((kind, flags, data), (0b0010, 0b0001, pcm))
        kind, flags, data = parse_sauc(sauc_audio_request(b'', sequence=3, final=True))
        self.assertEqual((kind, flags, data), (0b0010, 0b0011, b''))

    def test_sse_stream_yields_only_content_until_done(self):
        lines = [b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n', b'\n',
                 'data: {"choices":[{"delta":{"content":"你"}}]}\n'.encode(),
                 'data: {"choices":[{"delta":{"content":"好"}}]}\n'.encode(),
                 b'data: [DONE]\n',
                 'data: {"choices":[{"delta":{"content":"不该出现"}}]}\n'.encode()]
        self.assertEqual(list(iter_sse_content(lines)), ['你', '好'])

    def test_sse_stream_counts_web_search_tool_events(self):
        lines = [
            b'data: {"choices":[{"delta":{},"server_tool_event":{"type":"call_started","step":0}}]}\n',
            'data: {"choices":[{"delta":{"content":"今天"}}]}\n'.encode(),
            b'data: {"choices":[{"delta":{},"server_tool_event":{"type":"call_completed","step":0}}]}\n',
            b'data: [DONE]\n',
        ]
        stats = {}
        self.assertEqual(list(iter_sse_content(lines, stats)), ['今天'])
        self.assertEqual(stats['web_search_events'], 2)
        self.assertEqual(stats['web_search_calls'], 1)

    def test_build_system_role_includes_local_calendar_date(self):
        now = time.struct_time((2026, 12, 14, 15, 0, 0, 6, 348, -1))  # Sunday
        text = build_system_role('短提示。', now)
        self.assertIn('2026年12月14日星期日', text)
        self.assertIn('短提示。', text)

    def test_sentence_splitter_is_incremental_split_sentences(self):
        splitter, pieces = SentenceSplitter(limit=12), []
        for chunk in ['第一', '句。第二句', '！第三句还很长很长很长很长很长']:
            pieces += splitter.feed(chunk)
        pieces += splitter.flush()
        self.assertEqual(pieces, split_sentences('第一句。第二句！第三句还很长很长很长很长很长', limit=12))

    def test_server_response_decode_and_final_flag(self):
        kind, sequence, final, payload = sauc_decode(
            sauc_response(1, {'result': [{'text': '你好'}]}))
        self.assertEqual((kind, sequence, final), (0b1001, 1, False))
        self.assertEqual(payload['result'][0]['text'], '你好')
        _, _, final, _ = sauc_decode(sauc_response(2, {'result': []}, final=True))
        self.assertTrue(final)

    def test_error_frame_raises(self):
        with self.assertRaises(CascadeError) as caught:
            sauc_decode(sauc_error(45000001, 'invalid request'))
        self.assertIn('45000001', str(caught.exception))

    def test_tts_decode_accepts_documented_audio_nibble(self):
        pcm = b'\x00\x01' * 16
        odd = bytes((0x11, 0xB4, 0x10, 0)) + struct.pack('>II', 352, 7) + b'session' \
            + struct.pack('>I', len(pcm)) + pcm
        self.assertEqual(tts_decode(odd).payload, pcm)
        normal = bytes((0x11, 0xB4, 0x00, 0)) + struct.pack('>II', 352, 7) + b'session' \
            + struct.pack('>I', len(pcm)) + pcm
        self.assertEqual(tts_decode(normal).payload, pcm)

    def test_split_sentences(self):
        pieces = split_sentences('第一句。第二句！第三句还很长很长很长很长很长', limit=12)
        self.assertEqual(pieces, ['第一句。', '第二句！', '第三句还很长很长很长很长', '很长'])


class CascadeFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip_through_three_legs(self):
        captured = {}

        async def asr_service(ws):
            audio_count = 0
            async for message in ws:
                kind, flags, data = parse_sauc(message)
                if kind == 0b0001:
                    self.assertEqual(json.loads(data)['request']['model_name'], 'bigmodel')
                elif kind == 0b0010:
                    if flags & 0b0010:
                        await ws.send(sauc_response(2, {'result': [{'text': '今天天气怎么样'}]}, final=True))
                        return
                    audio_count += 1
                    if audio_count % 2 == 0:
                        await ws.send(sauc_response(1, {'result': [{'text': '今天' * audio_count}]}))

        async def tts_service(ws):
            async for message in ws:
                event, sid, data = client_frame(message)
                if event == 1:
                    await ws.send(server_frame(50, sid='conn'))
                elif event == 100:
                    payload = json.loads(data)
                    self.assertEqual(payload['req_params']['speaker'], make_cascade(0, 0).tts_speaker)
                    await ws.send(server_frame(150, {}, sid))
                elif event == 200:
                    payload = json.loads(data)
                    self.assertEqual(payload['namespace'], 'BidirectionalTTS')
                    self.assertTrue(payload['req_params']['text'])
                elif event == 102:
                    await ws.send(server_frame(352, b'\x01\x00' * 1200, sid))
                    await ws.send(server_frame(352, b'\x02\x00' * 1200, sid))
                    await ws.send(server_frame(351, {'text': 'ok'}, sid))
                    await ws.send(server_frame(152, {}, sid))

        def fake_chat_pieces(inner_self, request):
            captured['request'] = request
            yield from ['晴天。', '今天二十度。']

        async with serve(asr_service, '127.0.0.1', 0) as asr_server, \
                serve(tts_service, '127.0.0.1', 0) as tts_server:
            asr_port = asr_server.sockets[0].getsockname()[1]
            tts_port = tts_server.sockets[0].getsockname()[1]
            journal = FakeJournal()
            client = CascadeClient(make_settings(), journal,
                                   cascade=make_cascade(asr_port, tts_port))
            await client.open()
            turn = journal.new_turn('conversation')
            await client.begin(turn)
            for _ in range(25):
                await client.send_audio(b'\x00\x01' * 320)
            with patch.object(CascadeClient, '_chat_pieces', fake_chat_pieces):
                reply = await client.finish_input()

        self.assertEqual(turn.data['user_text'], '今天天气怎么样')
        self.assertEqual(turn.data['user_text_status'], 'final')
        self.assertTrue(reply.user_final)
        self.assertEqual(turn.data['assistant_text'], '晴天。今天二十度。')
        self.assertEqual(turn.data['spoken_text'], '晴天。今天二十度。')
        self.assertEqual(turn.data['assistant_text_status'], 'final')
        self.assertEqual(bytes(reply.audio), b'\x01\x00' * 1200 + b'\x02\x00' * 1200)
        self.assertEqual(reply.sentence_ends, [4800])
        self.assertTrue(reply.complete)
        self.assertEqual(client.history, [
            {'role': 'user', 'content': '今天天气怎么样'},
            {'role': 'assistant', 'content': '晴天。今天二十度。'}])
        messages = captured['request']['messages']
        self.assertEqual(messages[0]['role'], 'system')
        self.assertEqual(messages[-1], {'role': 'user', 'content': '今天天气怎么样'})
        self.assertEqual(captured['request']['model'], 'deepseek-flash')
        self.assertIs(captured['request']['stream'], True)
        self.assertTrue(all(name == 'reply' for name, _ in turn.audio_writes))
        await client.close()
        self.assertIsNone(client.ws)
        self.assertEqual(len(client.history), 2)  # plain close keeps context for the next turn
        await client.close(reset=True)
        self.assertFalse(client.history)

    async def test_first_sentence_reaches_tts_while_llm_still_streaming(self):
        first_sentence_seen = threading.Event()
        observed = {}

        async def asr_service(ws):
            async for message in ws:
                _, flags, _ = parse_sauc(message)
                if flags & 0b0010:
                    await ws.send(sauc_response(2, {'result': [{'text': '讲个故事'}]}, final=True))
                    return

        async def tts_service(ws):
            async for message in ws:
                event, sid, _ = client_frame(message)
                if event == 1:
                    await ws.send(server_frame(50, sid='conn'))
                elif event == 100:
                    await ws.send(server_frame(150, {}, sid))
                elif event == 200:
                    first_sentence_seen.set()
                elif event == 102:
                    await ws.send(server_frame(352, b'\x01\x00' * 100, sid))
                    await ws.send(server_frame(152, {}, sid))

        def slow_chat_pieces(inner_self, request):
            yield '第一句很短。'
            # Block like a DeepSeek stream that is still writing the second sentence.
            observed['early'] = first_sentence_seen.wait(5)
            yield '第二句。'

        async with serve(asr_service, '127.0.0.1', 0) as asr_server, \
                serve(tts_service, '127.0.0.1', 0) as tts_server:
            asr_port = asr_server.sockets[0].getsockname()[1]
            tts_port = tts_server.sockets[0].getsockname()[1]
            journal = FakeJournal()
            client = CascadeClient(make_settings(), journal,
                                   cascade=make_cascade(asr_port, tts_port))
            await client.open()
            turn = journal.new_turn('conversation')
            await client.begin(turn)
            for _ in range(25):
                await client.send_audio(b'\x00\x01' * 320)
            with patch.object(CascadeClient, '_chat_pieces', slow_chat_pieces):
                reply = await client.finish_input()
            await client.close()

        self.assertTrue(observed['early'], 'first sentence should go to TTS before DeepSeek finishes')
        self.assertEqual(bytes(reply.audio), b'\x01\x00' * 100)
        self.assertEqual(turn.data['assistant_text'], '第一句很短。第二句。')

    async def test_asr_error_surfaces_from_finish_input(self):
        async def asr_service(ws):
            async for message in ws:
                kind, flags, data = parse_sauc(message)
                if kind == 0b0010:
                    await ws.send(sauc_error(45000002, 'empty audio'))

        async with serve(asr_service, '127.0.0.1', 0) as asr_server:
            port = asr_server.sockets[0].getsockname()[1]
            journal = FakeJournal()
            client = CascadeClient(make_settings(), journal, cascade=make_cascade(port, port))
            turn = journal.new_turn('conversation')
            await client.begin(turn)
            await client.send_audio(b'\x00\x01' * 320)
            with self.assertRaises(CascadeError) as caught:
                await client.finish_input()
            self.assertIn('45000002', str(caught.exception))
            await client.close()

    async def test_missing_deepseek_key_rejected_at_open(self):
        settings = make_settings()
        journal = FakeJournal()
        client = CascadeClient(settings, journal, cascade=CascadeSettings(backend='cascade'))
        self.assertIsNone(client.ws)  # lazy check: construction is safe, open is not
        with self.assertRaises(ValueError):
            await client.open()


if __name__ == '__main__':
    unittest.main()
