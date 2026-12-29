"""Plan A+ cascade backend: Volcengine bigmodel ASR -> DeepSeek -> Doubao TTS 2.0.

Drop-in alternative to cloud.RealtimeClient with the same contract engine.py
expects, selected via RADIO_CLOUD_BACKEND=cascade (see backend.py). Protocol
facts follow the official documentation:
  - ASR  "大模型流式语音识别" v3 sauc      docs/6561/1354869
        4-byte binary frames without event numbers; the end of input is the
        last audio packet flagged as a "negative packet" (flags 0b0010).
  - TTS  "大模型语音合成 V3 双向流式"       docs/6561/1329505
        Same 4-byte header family as protocol.py; upstream events
        1/100/200/102, downstream 50/150/350/351/352/152/153.
  - LLM  DeepSeek OpenAI-compatible /chat/completions (text only).
"""
import asyncio
import contextlib
import gzip
import json
import os
import struct
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values
from websockets.asyncio.client import connect

from .protocol import Event, encode, decode as protocol_decode

_READY = object()

# sauc frame kinds and flags per docs/6561/1354869.
SAUC_FULL_CLIENT = 0b0001
SAUC_AUDIO_ONLY = 0b0010
SAUC_SERVER_RESPONSE = 0b1001
SAUC_SERVER_ERROR = 0b1111
SAUC_FLAGS_NONE = 0b0000
SAUC_FLAGS_SEQUENCE = 0b0001
SAUC_FLAGS_LAST = 0b0010

SYSTEM_ROLE = ('你是通过对讲机交流的中文语音助手。先直接回答问题，通常只说一到三句，'
               '尽量在十五秒内说完。不要使用Markdown、表格或长列表。听不清时简短请对方重说。'
               '使用清楚自然的普通话，语气友好，表达简洁。'
               '不要凭训练记忆编造今天的日期或过时新闻；实时信息请联网核实。')
_WEEKDAYS = '一二三四五六日'


def build_system_role(base, now=None):
    """Append the device-local calendar date so short voice questions like 今天几号 do not hallucinate."""
    now = now or time.localtime()
    hint = (f'今天是{now.tm_year}年{now.tm_mon}月{now.tm_mday}日星期{_WEEKDAYS[now.tm_wday]}'
            f'（设备本地时间）。问到今天/现在的日期或时间时直接用这条，不要猜。')
    return f'{base} {hint}'.strip()


class CascadeError(RuntimeError):
    pass


def sauc_json_request(payload, sequence=1):
    data = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode())
    header = bytes((0x11, SAUC_FULL_CLIENT << 4 | SAUC_FLAGS_SEQUENCE, 0x11, 0))
    return header + struct.pack('>i', sequence) + struct.pack('>I', len(data)) + data


def sauc_audio_request(pcm, sequence, final=False):
    # Official 负包: flags 0b0011 and a negative sequence. Always gzip the payload.
    data = gzip.compress(pcm or b'')
    if final:
        flags = SAUC_FLAGS_SEQUENCE | SAUC_FLAGS_LAST
        sequence = -abs(sequence)
    else:
        flags = SAUC_FLAGS_SEQUENCE
    header = bytes((0x11, SAUC_AUDIO_ONLY << 4 | flags, 0x01, 0))
    return header + struct.pack('>i', sequence) + struct.pack('>I', len(data)) + data


def sauc_decode(frame):
    """Returns (kind, sequence, final, payload) and raises on server error frames."""
    if not isinstance(frame, bytes) or len(frame) < 4:
        raise ValueError('Expected a binary protocol frame')
    version, header_size = frame[0] >> 4, (frame[0] & 15) * 4
    kind, flags = frame[1] >> 4, frame[1] & 15
    serialization, compression = frame[2] >> 4, frame[2] & 15
    if version != 1 or header_size != 4 or header_size > len(frame):
        raise ValueError('Invalid sauc frame header')
    pos = header_size

    def take(count):
        nonlocal pos
        if pos + count > len(frame):
            raise ValueError('Truncated sauc frame')
        chunk = frame[pos:pos + count]
        pos += count
        return chunk

    if kind == SAUC_SERVER_ERROR:
        code = struct.unpack('>I', take(4))[0]
        size = struct.unpack('>I', take(4))[0]
        raise CascadeError(f'ASR error {code}: {take(size).decode(errors="replace")}')
    sequence = None
    if flags & 1:
        sequence = struct.unpack('>i', take(4))[0]
    size = struct.unpack('>I', take(4))[0]
    data = take(size)
    if compression:
        data = gzip.decompress(data)
    if pos != len(frame):
        raise ValueError('Unexpected trailing sauc bytes')
    payload = json.loads(data) if serialization == 1 else data
    return kind, sequence, bool(flags & SAUC_FLAGS_LAST), payload



def asr_text(payload):
    """Extract transcript from a sauc result, which may be a dict or a list."""
    if not isinstance(payload, dict):
        return ''
    result = payload.get('result')
    if isinstance(result, dict):
        text = (result.get('text') or '').strip()
        if text:
            return text
        utterances = result.get('utterances') or []
        if isinstance(utterances, list):
            return ''.join((item.get('text') or '') for item in utterances if isinstance(item, dict)).strip()
        return ''
    if isinstance(result, list) and result and isinstance(result[0], dict):
        return (result[0].get('text') or '').strip()
    return ''


def tts_decode(frame):
    try:
        return protocol_decode(frame)
    except (ValueError, UnicodeDecodeError):
        # Docs describe audio responses with the JSON serialization nibble set;
        # reparse audio-only frames raw before giving up.
        if len(frame) >= 8:
            event = struct.unpack('>I', frame[4:8])[0]
            if event == 352 and (frame[1] >> 4) == 0b1011:
                pos = 8
                sid_size = struct.unpack('>I', frame[pos:pos + 4])[0]
                pos += 4 + sid_size
                size = struct.unpack('>I', frame[pos:pos + 4])[0]
                pos += 4
                return Event(352, frame[pos:pos + size], '', None)
        raise


def split_sentences(text, limit=80):
    pieces, buffer = [], ''
    for char in text:
        buffer += char
        if char in '。！？；!?;\n' or len(buffer) >= limit:
            pieces.append(buffer)
            buffer = ''
    if buffer:
        pieces.append(buffer)
    return pieces


@dataclass
class CascadeSettings:
    backend: str = 'e2e'
    deepseek_api_key: str = field(default='', repr=False)
    deepseek_base_url: str = 'https://api.deepseek.com'
    deepseek_model: str = 'deepseek-flash'
    deepseek_web_search: bool = True
    deepseek_max_tokens: int = 200
    deepseek_temperature: float = 1.0
    deepseek_timeout_seconds: float = 30
    asr_endpoint: str = 'wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async'
    asr_resource_id: str = 'volc.seedasr.sauc.duration'
    asr_send_interval: float = 0.1
    tts_endpoint: str = 'wss://openspeech.bytedance.com/api/v3/tts/bidirection'
    tts_resource_id: str = 'seed-tts-2.0'
    tts_speaker: str = 'zh_male_m191_uranus_bigtts'
    tts_sample_rate: int = 24000
    tts_speech_rate: int = 0
    history_limit: int = 12
    system_role: str = SYSTEM_ROLE

    @classmethod
    def load(cls, path=None):
        env = dict(os.environ)
        if path and Path(path).exists():
            env = {**dotenv_values(path), **env}
        text_keys = {'backend': 'RADIO_CLOUD_BACKEND',
                     'deepseek_api_key': 'DEEPSEEK_API_KEY',
                     'deepseek_base_url': 'DEEPSEEK_BASE_URL',
                     'deepseek_model': 'DEEPSEEK_MODEL',
                     'asr_endpoint': 'VOLC_ASR_ENDPOINT',
                     'asr_resource_id': 'VOLC_ASR_RESOURCE_ID',
                     'tts_endpoint': 'VOLC_TTS_ENDPOINT',
                     'tts_resource_id': 'VOLC_TTS_RESOURCE_ID',
                     'tts_speaker': 'VOLC_TTS_SPEAKER'}
        int_keys = {'deepseek_max_tokens': 'DEEPSEEK_MAX_TOKENS',
                    'deepseek_temperature': 'DEEPSEEK_TEMPERATURE',
                    'deepseek_timeout_seconds': 'DEEPSEEK_TIMEOUT_SECONDS',
                    'asr_send_interval': 'VOLC_ASR_SEND_INTERVAL',
                    'tts_sample_rate': 'VOLC_TTS_SAMPLE_RATE',
                    'tts_speech_rate': 'VOLC_TTS_SPEECH_RATE',
                    'history_limit': 'RADIO_HISTORY_LIMIT'}
        args = {}
        for key, name in text_keys.items():
            value = env.get(name)
            if value:
                args[key] = value
        for key, name in int_keys.items():
            value = env.get(name)
            if value:
                args[key] = float(value) if key in ('deepseek_temperature', 'deepseek_timeout_seconds', 'asr_send_interval') else int(value)
        flag = env.get('DEEPSEEK_WEB_SEARCH')
        if flag:
            normalized = flag.strip().lower()
            if normalized not in ('1', 'true', 'yes', 'on', '0', 'false', 'no', 'off'):
                raise ValueError('DEEPSEEK_WEB_SEARCH must be true/false (1/0, on/off)')
            args['deepseek_web_search'] = normalized in ('1', 'true', 'yes', 'on')
        return cls(**args)


def iter_sse_content(lines, stats=None):
    """Yield text deltas from an OpenAI-style SSE stream ('data: {...}' lines, ends with [DONE]).

    DeepSeek web-tool progress arrives beside delta as choices[0].server_tool_event; when
    stats is a dict, count those events so the journal can show whether a search ran.
    """
    for raw in lines:
        line = (raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else raw).strip()
        if not line.startswith('data:'):
            continue
        payload = line[5:].strip()
        if payload == '[DONE]':
            return
        body = json.loads(payload)
        choices = body.get('choices') or []
        if not choices:
            continue
        choice = choices[0]
        event = choice.get('server_tool_event')
        if stats is not None and isinstance(event, dict):
            stats['web_search_events'] = stats.get('web_search_events', 0) + 1
            if event.get('type') == 'call_started':
                stats['web_search_calls'] = stats.get('web_search_calls', 0) + 1
        content = (choice.get('delta') or {}).get('content')
        if content:
            yield content


class SentenceSplitter:
    """Incremental split_sentences(): returns complete pieces as the LLM text arrives."""

    def __init__(self, limit=80):
        self.limit = limit
        self.buffer = ''

    def feed(self, text):
        pieces = []
        for char in text:
            self.buffer += char
            if char in '。！？；!?;\n' or len(self.buffer) >= self.limit:
                pieces.append(self.buffer)
                self.buffer = ''
        return pieces

    def flush(self):
        piece, self.buffer = self.buffer, ''
        return [piece] if piece else []


class _TtsStream:
    """One TTS 2.0 bidirectional session. Text can be streamed in while the LLM is still writing."""

    def __init__(self, client, turn, reply):
        self.client, self.turn, self.reply = client, turn, reply
        self.ws = None
        self.session_id = str(uuid.uuid4())
        self.reader = None
        self.pieces = 0

    async def open(self):
        c = self.client
        headers, connect_id = c._auth_headers(c.cascade.tts_resource_id)
        self.ws = await connect(c.cascade.tts_endpoint, additional_headers=headers,
                                open_timeout=10, close_timeout=2, ping_interval=20,
                                max_size=8 * 1024 * 1024, max_queue=64, proxy=None)
        c.journal.emit('tts_connected', connect_id=connect_id,
                       log_id=self.ws.response.headers.get('X-Tt-Logid'))
        await self.ws.send(encode(1))
        await c._expect(self.ws, 50)
        await self.ws.send(encode(100, {
            'user': {'uid': 'walkie-radio'},
            'req_params': {'speaker': c.cascade.tts_speaker,
                           'audio_params': {'format': 'pcm',
                                            'sample_rate': c.cascade.tts_sample_rate},
                           'speech_rate': c.cascade.tts_speech_rate}}, self.session_id))
        await c._expect(self.ws, 150)
        self.turn.event('tts_ready')
        self.reader = asyncio.create_task(self._read())

    async def send(self, piece):
        if not piece:
            return
        await self.ws.send(encode(200, {
            'user': {'uid': 'walkie-radio'}, 'event': 200,
            'namespace': 'BidirectionalTTS', 'req_params': {'text': piece}}, self.session_id))
        self.pieces += 1

    async def finish(self):
        await self.ws.send(encode(102, {}, self.session_id))
        self.turn.event('tts_requested', speaker=self.client.cascade.tts_speaker, pieces=self.pieces)
        await self.reader

    async def _read(self):
        c, reply, turn = self.client, self.reply, self.turn
        while True:
            event = await c._tts_recv(self.ws)
            if event.event == 352:
                if not isinstance(event.payload, (bytes, bytearray)):
                    raise CascadeError('Expected PCM bytes for TTSResponse')
                if len(reply.audio) + len(event.payload) > c.cascade.tts_sample_rate * 2 * 60:
                    raise CascadeError('Reply exceeded 60-second buffer limit')
                if not reply.audio:
                    turn.event('first_reply_audio')
                reply.audio.extend(event.payload)
                turn.audio('reply', bytes(event.payload))
            elif event.event == 351:
                reply.sentence_ends.append(len(reply.audio))
            elif event.event == 152:
                turn.event('reply_audio_complete')
                return
            else:
                c.journal.emit('tts_event', event_id=event.event,
                               payload=c._redact(event.payload) if isinstance(event.payload, dict)
                               else len(event.payload))

    async def close(self):
        if self.reader is not None:
            if not self.reader.done():
                self.reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.reader
            self.reader = None
        if self.ws is not None:
            with contextlib.suppress(Exception):
                await self.ws.close()
            self.ws = None


class CascadeReply:
    def __init__(self, turn):
        self.turn = turn
        self.audio = bytearray()
        self.sentence_ends = []
        self.user_final = False
        self.asr_ended = self.chat_ended = self.tts_ended = False
        self.ignored = False  # set when the wake-word gate rejects this turn

    @property
    def complete(self):
        return self.asr_ended and self.chat_ended and self.tts_ended


class CascadeClient:
    """Same lifecycle contract as cloud.RealtimeClient; three cloud legs instead of one."""

    def __init__(self, settings, journal, env_file=None, cascade=None):
        self.settings, self.journal = settings, journal
        self.cascade = cascade or CascadeSettings.load(env_file)
        self.ws = None
        self.asr = None
        self.reply = None
        self.collector = None
        self.pending = bytearray()
        self.next_send = 0.0
        self.history = []
        self.interceptor = None
        self.gate = None  # optional wake-word hook: gate(text, turn) -> bool

    def _redact(self, text):
        value = str(text)
        for secret in (self.cascade.deepseek_api_key, self.settings.api_key,
                       self.settings.app_id, self.settings.access_key):
            if secret:
                value = value.replace(secret, '[REDACTED]')
        return value

    def require_credentials(self):
        self.settings.require_credentials()
        if not self.cascade.deepseek_api_key:
            raise ValueError('Missing credentials: fill DEEPSEEK_API_KEY in radio-agent/.env '
                             '(required by RADIO_CLOUD_BACKEND=cascade)')

    def _auth_headers(self, resource_id, sequence=None):
        connect_id = str(uuid.uuid4())
        headers = {'X-Api-Resource-Id': resource_id, 'X-Api-Connect-Id': connect_id,
                   'X-Api-Request-Id': connect_id}
        if sequence is not None:
            headers['X-Api-Sequence'] = str(sequence)
        if self.settings.api_key:
            headers['X-Api-Key'] = self.settings.api_key
        else:
            # ASR docs name the app id header X-Api-App-Key; TTS docs show both
            # spellings, so send both to stay compatible with either console.
            headers['X-Api-App-Key'] = self.settings.app_id
            headers['X-Api-App-ID'] = self.settings.app_id
            headers['X-Api-Access-Key'] = self.settings.access_key
        return headers, connect_id

    async def open(self):
        self.require_credentials()
        self.ws = _READY

    async def begin(self, turn):
        if self.collector is not None:
            raise RuntimeError('Previous turn is still active')
        if self.ws is None:
            await self.open()
        self.reply = CascadeReply(turn)
        headers, connect_id = self._auth_headers(self.cascade.asr_resource_id, sequence=-1)
        self.asr = await connect(self.cascade.asr_endpoint, additional_headers=headers,
                                  open_timeout=10, close_timeout=2, ping_interval=20,
                                  max_size=8 * 1024 * 1024, max_queue=64, proxy=None)
        self.journal.emit('asr_connected', connect_id=connect_id,
                          log_id=self.asr.response.headers.get('X-Tt-Logid'))
        request = {'user': {'uid': 'walkie-radio'},
                   'audio': {'format': 'pcm', 'codec': 'raw', 'rate': 16000, 'bits': 16, 'channel': 1},
                   'request': {'model_name': 'bigmodel', 'enable_itn': True,
                               'enable_punc': True, 'enable_nonstream': True}}
        await self.asr.send(sauc_json_request(request, sequence=1))
        self.asr_sequence = 1
        turn.data.update(session_id=connect_id, dialog_id='')
        turn.save()
        self.pending.clear()
        self.next_send = 0.0
        self.collector = asyncio.create_task(self._collect_asr())

    async def _collect_asr(self):
        while True:
            frame = await self.asr.recv()
            kind, sequence, final, payload = sauc_decode(frame)
            if kind != SAUC_SERVER_RESPONSE:
                continue
            if isinstance(payload, dict):
                self.journal.emit('asr_event', sequence=sequence, final=final,
                                  payload=self._redact(payload))
                text = asr_text(payload)
                if text:
                    self.reply.turn.data['user_text'] = text
                    self.reply.turn.data['user_text_status'] = 'final' if final else 'partial'
                    self.reply.turn.save()
            if final:
                self.reply.asr_ended = True
                self.reply.user_final = True
                return self.reply

    async def _flush_audio(self, final=False):
        if self.asr is None:
            return
        packet = bytes(self.pending)
        self.pending.clear()
        if packet or final:
            self.asr_sequence += 1
            frame = sauc_audio_request(packet, self.asr_sequence, final=final)
            await asyncio.wait_for(self.asr.send(frame), 5)

    async def send_audio(self, packet):
        if self.collector.done():
            self.collector.result()  # propagate early ASR errors
            raise CascadeError('ASR session ended before client finished input')
        # Merge 20 ms uplink packets to the 100~200 ms cadence sauc recommends.
        self.pending.extend(packet)
        now = time.monotonic()
        if now < self.next_send:
            return
        await self._flush_audio()
        self.next_send = max(self.next_send + self.cascade.asr_send_interval, now)

    async def finish_input(self):
        await self._flush_audio(final=True)  # trailing audio plus the negative packet
        turn = self.reply.turn
        turn.event('input_committed')
        try:
            result = await asyncio.wait_for(self.collector, self.settings.reply_timeout_seconds)
        except TimeoutError:
            seconds = self.settings.reply_timeout_seconds
            raise CascadeError(f'等待语音识别结果超时（{seconds:g}秒）') from None
        self.collector = None
        if self.asr:
            with contextlib.suppress(Exception):
                await self.asr.close()
            self.asr = None
        question = turn.data.get('user_text', '')
        if not question:
            result.ignored = True
            result.ignored_reason = 'empty_transcript'
            turn.event('reply_suppressed', reason='empty_transcript')
            return result
        if self.gate is not None:
            # Wake-word gate runs before DeepSeek/TTS: an ignored turn costs no LLM call.
            if not self.gate(question, turn):
                result.ignored = True
                turn.event('reply_suppressed', reason='no_wake_word')
                return result
            question = turn.data.get('command_text') or question
        if not result.user_final:
            turn.event('transcript_incomplete', role='user')

        intercepted = None
        if self.interceptor is not None:
            intercepted = await self.interceptor(question, turn)
        if intercepted is None:
            text = await self._answer_streamed(question, turn, result)
        else:
            text = intercepted
            turn.data['assistant_text'] = text
            turn.data['assistant_text_status'] = 'final'
            turn.data['spoken_text'] = text
            turn.save()
            turn.event('text_complete')
            await self._speak_text(text, turn, result)
        if not result.audio:
            raise CascadeError('Cloud returned no reply audio')
        result.chat_ended = True
        result.tts_ended = True
        if intercepted is None:
            self.history.append({'role': 'user', 'content': question})
            self.history.append({'role': 'assistant', 'content': text})
            excess = len(self.history) - 2 * self.cascade.history_limit
            if excess > 0:
                del self.history[:excess]
        return result

    async def speak(self, text, turn):
        """Synthesize a fixed line with the cascade TTS only (no ASR, no LLM).

        Used by the router to confirm a voice command in the same turn. Returns
        a CascadeReply whose audio/sentence_ends the caller can air."""
        reply = CascadeReply(turn)
        await self._speak_text(text, turn, reply)
        if not reply.audio:
            raise CascadeError('TTS returned no audio')
        return reply

    def _chat_request(self, messages):
        model = self.cascade.deepseek_model
        # The web-search server tool is documented for deepseek-flash. The old
        # deepseek-chat name does not get that tool, so remap it when search is on.
        if self.cascade.deepseek_web_search and model == 'deepseek-chat':
            model = 'deepseek-flash'
        request = {'model': model, 'messages': messages,
                   'max_tokens': self.cascade.deepseek_max_tokens,
                   'temperature': self.cascade.deepseek_temperature, 'stream': True,
                   'thinking': {'type': 'disabled'}}
        if self.cascade.deepseek_web_search:
            request['tools'] = [{'type': 'deepseek_web_search'}]
        return request

    def _chat_pieces(self, request, stats=None):
        """Blocking generator of DeepSeek text deltas; runs in a worker thread."""
        data = json.dumps(request, ensure_ascii=False).encode()
        url = self.cascade.deepseek_base_url.rstrip('/') + '/chat/completions'
        req = urllib.request.Request(url, data=data, headers={
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'Authorization': f'Bearer {self.cascade.deepseek_api_key}'})
        with urllib.request.urlopen(req, timeout=self.cascade.deepseek_timeout_seconds) as response:
            yield from iter_sse_content(response, stats)

    async def _stream_chat(self, request, stats=None):
        """Async generator over DeepSeek text deltas. Each wait is bounded by the idle timeout."""
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        done = object()

        def worker():
            try:
                for piece in self._chat_pieces(request, stats):
                    loop.call_soon_threadsafe(queue.put_nowait, piece)
            except BaseException as exc:
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            else:
                loop.call_soon_threadsafe(queue.put_nowait, done)

        worker_task = asyncio.create_task(asyncio.to_thread(worker))
        timeout = self.cascade.deepseek_timeout_seconds
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout)
                except TimeoutError:
                    raise CascadeError(f'DeepSeek stream stalled for {timeout:g}s') from None
                if item is done:
                    return
                if isinstance(item, BaseException):
                    raise CascadeError(f'DeepSeek request failed: {self._redact(item)}') from item
                yield item
        finally:
            if not worker_task.done():
                worker_task.cancel()

    async def _finish_tts(self, tts):
        try:
            await asyncio.wait_for(tts.finish(), self.settings.reply_timeout_seconds)
        except TimeoutError:
            seconds = self.settings.reply_timeout_seconds
            raise CascadeError(f'等待语音合成超时（{seconds:g}秒）') from None

    async def _answer_streamed(self, question, turn, reply):
        """LLM -> TTS pipeline: each finished sentence goes to TTS while DeepSeek keeps writing."""
        base_role = self.settings.system_role or self.cascade.system_role
        system = build_system_role(base_role)
        messages = ([{'role': 'system', 'content': system}]
                    + list(self.history) + [{'role': 'user', 'content': question}])
        request = self._chat_request(messages)
        tts = _TtsStream(self, turn, reply)
        opening = asyncio.create_task(asyncio.wait_for(tts.open(), self.settings.reply_timeout_seconds))
        splitter, parts, stats = SentenceSplitter(), [], {}
        turn.event('llm_request', model=request['model'], messages=len(messages),
                   web_search=bool(self.cascade.deepseek_web_search), thinking='disabled', stream=True)
        try:
            async for piece in self._stream_chat(request, stats):
                if not parts:
                    turn.event('llm_first_text')
                parts.append(piece)
                for sentence in splitter.feed(piece):
                    await opening
                    await tts.send(sentence)
            for sentence in splitter.flush():
                await opening
                await tts.send(sentence)
            text = ''.join(parts).strip()
            turn.event('llm_response', chars=len(text),
                       web_search_events=stats.get('web_search_events', 0),
                       web_search_calls=stats.get('web_search_calls', 0))
            if not text:
                raise CascadeError('LLM returned empty text')
            await opening
            turn.data['assistant_text'] = text
            turn.data['assistant_text_status'] = 'final'
            turn.data['spoken_text'] = text
            turn.save()
            turn.event('text_complete')
            await self._finish_tts(tts)
            return text
        finally:
            if not opening.done():
                opening.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await opening
            await tts.close()

    async def _speak_text(self, text, turn, reply):
        """Fixed text through TTS only (no LLM): intercepted replies and speak()."""
        tts = _TtsStream(self, turn, reply)
        try:
            await asyncio.wait_for(tts.open(), self.settings.reply_timeout_seconds)
            for piece in split_sentences(text):
                await tts.send(piece)
            await self._finish_tts(tts)
        finally:
            await tts.close()

    async def _tts_recv(self, ws):
        event = tts_decode(await ws.recv())
        if event.error_code is not None or event.event in (51, 153):
            raise CascadeError(f'TTS error {event.error_code}: {self._redact(event.payload)}')
        return event

    async def _expect(self, ws, expected):
        while True:
            event = await self._tts_recv(ws)
            self.journal.emit('tts_event', event_id=event.event,
                              payload=self._redact(event.payload) if isinstance(event.payload, dict) else len(event.payload))
            if event.event == expected:
                return event

    async def close(self, reset=False):
        if self.collector:
            self.collector.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.collector
            self.collector = None
        if self.asr:
            with contextlib.suppress(Exception):
                await self.asr.close()
            self.asr = None
        self.pending.clear()
        self.reply = None
        self.ws = None
        if reset:
            self.history.clear()
